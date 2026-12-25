-- Print the DDL of one PL/SQL unit that has a source line over 4,000 bytes. backup_db.sql calls this from its generated
-- driver, while the spool file is open: arguments are the DBMS_METADATA type and the object name.
VARIABLE mirror_ddl CLOB

DECLARE
  l_ddl CLOB;

  -- GET_DDL and ALL_SOURCE return a line over 4,000 bytes in pieces cut at byte 4,000, also inside a character, and
  -- GET_DDL then shows U+FFFD there. The bytes on both sides of the cut are the character; the text around it finds it.
  PROCEDURE mend_cut_lines(p_ddl IN OUT NOCOPY CLOB, p_owner VARCHAR2, p_type VARCHAR2, p_name VARCHAR2) IS
    l_left RAW(4000);
    l_right RAW(4000);
    l_tail PLS_INTEGER;
    l_head PLS_INTEGER;
    l_before VARCHAR2(400);
    l_after VARCHAR2(400);
    l_shown VARCHAR2(40);
    l_cut PLS_INTEGER;
    l_from PLS_INTEGER := 1;

    FUNCTION continues_character(p_bytes RAW, p_at PLS_INTEGER) RETURN BOOLEAN IS
    BEGIN
      RETURN UTL_RAW.BIT_AND(UTL_RAW.SUBSTR(p_bytes, p_at, 1), HEXTORAW('C0')) = HEXTORAW('80');
    END continues_character;
  BEGIN
    FOR piece IN (
      SELECT text FROM all_source
       WHERE owner = p_owner AND name = p_name AND type IN (p_type, p_type || ' BODY')
       ORDER BY type, line
    ) LOOP
      l_right := UTL_RAW.CAST_TO_RAW(piece.text);
      IF UTL_RAW.LENGTH(l_left) = 4000 AND continues_character(l_right, 1) THEN
        l_tail := 1;
        WHILE l_tail < 4 AND continues_character(l_left, -l_tail) LOOP l_tail := l_tail + 1; END LOOP;
        l_head := 1;
        WHILE l_head < UTL_RAW.LENGTH(l_right) AND continues_character(l_right, l_head + 1) LOOP l_head := l_head + 1; END LOOP;
        l_before := SUBSTR(UTL_RAW.CAST_TO_VARCHAR2(UTL_RAW.SUBSTR(l_left, 1, 4000 - l_tail)), -50);
        l_after := CASE WHEN l_head < UTL_RAW.LENGTH(l_right)
                        THEN SUBSTR(UTL_RAW.CAST_TO_VARCHAR2(UTL_RAW.SUBSTR(l_right, l_head + 1)), 1, 50) END;
        l_shown := NULL;
        FOR l_marks IN 1 .. l_tail + l_head LOOP
          l_shown := l_shown || UNISTR('\FFFD');
          l_cut := DBMS_LOB.INSTR(p_ddl, l_before || l_shown || l_after, l_from);
          IF l_cut > 0 THEN
            l_cut := l_cut + LENGTH2(l_before);  -- a CLOB counts a 4-byte character as two
            p_ddl := SUBSTR(p_ddl, 1, l_cut - 1)
                     || UTL_RAW.CAST_TO_VARCHAR2(UTL_RAW.CONCAT(UTL_RAW.SUBSTR(l_left, -l_tail), UTL_RAW.SUBSTR(l_right, 1, l_head)))
                     || SUBSTR(p_ddl, l_cut + l_marks);
            l_from := l_cut;
            EXIT;
          END IF;
        END LOOP;
      END IF;
      l_left := l_right;
    END LOOP;
  END mend_cut_lines;
BEGIN
  l_ddl := DBMS_METADATA.GET_DDL('&1', '&2', '&&target_schema');
  IF '&1' = 'TYPE_SPEC' THEN
    l_ddl := REPLACE(
      l_ddl,
      CHR(10) || ' ALTER TYPE "' || UPPER('&&target_schema') || '"."' || '&2' || '" ',
      CHR(10) || '/' || CHR(10) || 'ALTER TYPE "' || UPPER('&&target_schema') || '"."' || '&2' || '" '
    );
  END IF;
  mend_cut_lines(l_ddl, UPPER('&&target_schema'),
                 CASE '&1' WHEN 'PACKAGE_SPEC' THEN 'PACKAGE' WHEN 'TYPE_SPEC' THEN 'TYPE' ELSE REPLACE('&1', '_', ' ') END, '&2');
  :mirror_ddl := l_ddl;
END;
/

SELECT :mirror_ddl FROM DUAL;
