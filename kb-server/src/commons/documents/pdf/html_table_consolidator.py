#!/usr/bin/env python3
"""
HTML Table Consolidator

This script merges consecutive HTML tables that were split due to PDF page breaks.
These tables should logically be one table but were separated during PDF conversion.
"""

import re
import argparse
from typing import List, Tuple
from bs4 import BeautifulSoup, Tag
import sys


class HTMLTableConsolidator:
    def __init__(self):
        self.html_table_pattern = re.compile(
            r'<table[^>]*>.*?</table>', 
            re.DOTALL | re.IGNORECASE
        )
    
    def extract_html_tables_with_positions(self, content: str) -> List[Tuple[str, int, int]]:
        """
        Extract HTML tables from content with their positions.
        
        Returns:
            List of tuples: (table_html, start_pos, end_pos)
        """
        tables = []
        for match in self.html_table_pattern.finditer(content):
            table_html = match.group(0)
            start_pos = match.start()
            end_pos = match.end()
            tables.append((table_html, start_pos, end_pos))
        
        return tables
    
    def get_table_column_count(self, table_html: str) -> int:
        """
        Get the effective column count of an HTML table by analyzing the first row.
        """
        soup = BeautifulSoup(table_html, 'html.parser')
        table = soup.find('table')
        
        if not table:
            return 0
        
        first_row = table.find('tr')
        if not first_row:
            return 0
        
        col_count = 0
        for cell in first_row.find_all(['td', 'th']):
            colspan = int(cell.get('colspan', 1))
            col_count += colspan
        
        return col_count
    
    def tables_can_be_merged(self, table1_html: str, table2_html: str) -> bool:
        """
        Check if two consecutive HTML tables can be merged.
        They can be merged if they have the same column structure.
        """
        col_count1 = self.get_table_column_count(table1_html)
        col_count2 = self.get_table_column_count(table2_html)
        
        return col_count1 == col_count2 and col_count1 > 0
    
    def merge_html_tables(self, table_htmls: List[str]) -> str:
        """
        Merge multiple HTML tables into one table.
        """
        if not table_htmls:
            return ""
        
        if len(table_htmls) == 1:
            return table_htmls[0]
        
        # Parse all tables
        all_rows = []
        
        for table_html in table_htmls:
            soup = BeautifulSoup(table_html, 'html.parser')
            table = soup.find('table')
            
            if table:
                rows = table.find_all('tr')
                all_rows.extend(rows)
        
        if not all_rows:
            return table_htmls[0]
        
        # Create new merged table
        merged_soup = BeautifulSoup('<table></table>', 'html.parser')
        merged_table = merged_soup.find('table')
        
        # Add all rows to the merged table
        for row in all_rows:
            # Create a copy of the row to avoid reference issues
            new_row = merged_soup.new_tag('tr')
            new_row.attrs = row.attrs.copy()
            
            for cell in row.find_all(['td', 'th']):
                new_cell = merged_soup.new_tag(cell.name)
                new_cell.attrs = cell.attrs.copy()
                new_cell.string = cell.get_text() if cell.get_text().strip() else ""
                new_row.append(new_cell)
            
            merged_table.append(new_row)
        
        return str(merged_soup)
    
    def find_consecutive_mergeable_tables(self, tables: List[Tuple[str, int, int]], content: str = "") -> List[List[int]]:
        """
        Find groups of consecutive HTML tables that can be merged.
        
        Args:
            tables: List of tuples (table_html, start_pos, end_pos)
            content: Full content string to check what's between tables (optional)
        
        Returns:
            List of lists, where each inner list contains indices of tables that can be merged.
        """
        if not tables:
            return []
        
        groups = []
        current_group = [0]
        
        for i in range(1, len(tables)):
            prev_table_html = tables[i-1][0]
            curr_table_html = tables[i][0]
            prev_end = tables[i-1][2]
            curr_start = tables[i][1]
            
            # Check if tables can be merged (same column structure)
            can_merge = self.tables_can_be_merged(prev_table_html, curr_table_html)
            
            if can_merge:
                # If content string is provided, check if content between is whitespace only
                if content:
                    between_text = content[prev_end:curr_start]
                    # Check if between_text is only whitespace
                    if between_text.strip():
                        # Content between tables is not whitespace, don't merge
                        can_merge = False
                else:
                    # Fallback: use length threshold of 10 when content is not provided
                    content_between = curr_start - prev_end
                    if content_between > 10:
                        can_merge = False
            
            if can_merge:
                current_group.append(i)
            else:
                if len(current_group) > 1:
                    groups.append(current_group)
                current_group = [i]
        
        # Add last group if it has multiple tables
        if len(current_group) > 1:
            groups.append(current_group)
        
        return groups
    
    def consolidate_html_tables(self, content: str) -> str:
        """
        Consolidate consecutive HTML tables that should be merged.
        """
        tables = self.extract_html_tables_with_positions(content)
        
        if not tables:
            return content
        
        merge_groups = self.find_consecutive_mergeable_tables(tables, content)
        
        if not merge_groups:
            return content
        
        # Process merge groups in reverse order to maintain positions
        result_content = content
        
        for group in reversed(merge_groups):
            # Get table HTMLs for this group
            table_htmls = [tables[idx][0] for idx in group]
            
            # Merge the tables
            merged_table = self.merge_html_tables(table_htmls)
            
            # Get positions
            first_table_start = tables[group[0]][1]
            last_table_end = tables[group[-1]][2]
            
            # Replace all tables in this group with the merged table
            result_content = (
                result_content[:first_table_start] +
                merged_table +
                result_content[last_table_end:]
            )
        
        return result_content
    
    def analyze_file(self, input_path: str):
        """
        Analyze HTML tables in a file and report mergeable groups.
        """
        try:
            with open(input_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except FileNotFoundError:
            print(f"Error: File '{input_path}' not found.", file=sys.stderr)
            return
        except Exception as e:
            print(f"Error reading file '{input_path}': {e}", file=sys.stderr)
            return
        
        tables = self.extract_html_tables_with_positions(content)
        
        if not tables:
            print(f"No HTML tables found in {input_path}")
            return
        
        print(f"Analysis of '{input_path}':")
        print(f"Found {len(tables)} HTML tables:")
        
        for i, (table_html, start_pos, end_pos) in enumerate(tables):
            # Find line numbers
            lines_before = content[:start_pos].count('\n')
            lines_after = content[:end_pos].count('\n')
            
            col_count = self.get_table_column_count(table_html)
            
            print(f"  Table {i+1}: Lines {lines_before + 1}-{lines_after + 1}, "
                  f"{col_count} columns")
        
        merge_groups = self.find_consecutive_mergeable_tables(tables)
        if merge_groups:
            print(f"\nFound {len(merge_groups)} mergeable groups:")
            for i, group in enumerate(merge_groups):
                table_nums = [str(j+1) for j in group]
                print(f"  Group {i+1}: Tables {', '.join(table_nums)} can be merged")
        else:
            print("\nNo mergeable table groups found.")
    
    def process_file(self, input_path: str, output_path: str = None) -> str:
        """
        Process a file to consolidate HTML tables.
        """
        try:
            with open(input_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except FileNotFoundError:
            print(f"Error: File '{input_path}' not found.", file=sys.stderr)
            return ""
        except Exception as e:
            print(f"Error reading file '{input_path}': {e}", file=sys.stderr)
            return ""
        
        # Find tables and mergeable groups
        tables = self.extract_html_tables_with_positions(content)
        
        if not tables:
            print(f"No HTML tables found in {input_path}")
            if output_path:
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write(content)
            return content
        
        merge_groups = self.find_consecutive_mergeable_tables(tables, content)
        
        print(f"Found {len(tables)} HTML tables")
        if merge_groups:
            print(f"Found {len(merge_groups)} mergeable groups")
            
            # Consolidate tables
            consolidated_content = self.consolidate_html_tables(content)
            
            if output_path:
                try:
                    with open(output_path, 'w', encoding='utf-8') as f:
                        f.write(consolidated_content)
                    print(f"Consolidated content saved to {output_path}")
                except Exception as e:
                    print(f"Error writing to {output_path}: {e}", file=sys.stderr)
            
            return consolidated_content
        else:
            print("No mergeable table groups found")
            if output_path:
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write(content)
            return content

    def process_content(self,content:str) -> str:
        # Find tables and mergeable groups
        tables = self.extract_html_tables_with_positions(content)
        if not tables:
            return content
        merge_groups = self.find_consecutive_mergeable_tables(tables)
        print(f"Found {len(tables)} HTML tables")
        if merge_groups:
            print(f"Found {len(merge_groups)} mergeable groups")
            # Consolidate tables
            consolidated_content = self.consolidate_html_tables(content)
            return consolidated_content
        else:
            print("No mergeable table groups found")
            return content

def main():
    parser = argparse.ArgumentParser(
        description='Consolidate consecutive HTML tables that were split due to PDF page breaks',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Analyze HTML tables in a file
  python html_table_consolidator.py -a input.md
  
  # Consolidate HTML tables and save to new file
  python html_table_consolidator.py -i input.md -o output.md
  
  # Consolidate HTML tables and print to stdout
  python html_table_consolidator.py -i input.md
        """
    )
    
    parser.add_argument('-i', '--input', required=False, default='/Users/canvas/git_repo/tmp/xxxxx.md',
                       help='Input file with HTML tables')
    parser.add_argument('-o', '--output',
                       help='Output file (if not specified, prints to stdout)')
    parser.add_argument('-a', '--analyze', action='store_true',
                       help='Only analyze the file without consolidating')
    
    args = parser.parse_args()
    
    consolidator = HTMLTableConsolidator()
    
    if args.analyze:
        consolidator.analyze_file(args.input)
    else:
        consolidated_content = consolidator.process_file(args.input, args.output)
        if not args.output:
            print("=" * 50)
            print("CONSOLIDATED CONTENT:")
            print("=" * 50)
            print(consolidated_content)


if __name__ == '__main__':
    main()