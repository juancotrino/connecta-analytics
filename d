[1mdiff --git a/app/modules/processor.py b/app/modules/processor.py[m
[1mindex 18ff4ee..37dd2a6 100644[m
[1m--- a/app/modules/processor.py[m
[1m+++ b/app/modules/processor.py[m
[36m@@ -2308,8 +2308,6 @@[m [mdef getVarsForPlantilla(spss_file: BytesIO):[m
     row_num = 2[m
 [m
     vars_to_ignore = [[m
[31m-        "s1",[m
[31m-        "s2",[m
         "Response_ID",[m
         "IMAGEN",[m
         "MARCA",[m
[36m@@ -4067,8 +4065,8 @@[m [mdef get_diferences_with_kpis(xlsx_pretables_file: BytesIO, xlsx_kpis_list: Bytes[m
                 cell.hyperlink = f"#{safe_name}!A1"[m
                 cell.font = enlace[m
                 cell.border=simple_border[m
[31m-        merge_with_border_range(ws_index,f"M{start_row_tables}:M{start_row_tables+len(grillas_sheets)-1}",complete_border)[m
[31m-        apply_outer_border_range(ws_index,f"N{start_row_tables}:O{start_row_tables+len(grillas_sheets)-1}",style_border_tables)[m
[32m+[m[32m        merge_with_border_range(ws_index,f"M{start_row_tables}:M{start_row_tables+len(abiertas_sheets)-1}",complete_border)[m
[32m+[m[32m        apply_outer_border_range(ws_index,f"N{start_row_tables}:O{start_row_tables+len(abiertas_sheets)-1}",style_border_tables)[m
 [m
     for row in ws_index.iter_rows():[m
         for cell in row:[m
