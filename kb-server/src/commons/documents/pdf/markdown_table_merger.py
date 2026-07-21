#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Markdown Table Merger

A tool to merge split markdown tables that were separated during PDF-to-markdown conversion.
Handles tables with different row/column counts, but only merges tables with matching column counts.
"""

import re
import sys
import argparse
from typing import List, Tuple, Optional


class MarkdownTableMerger:
    """Merges split markdown tables in markdown documents."""
    
    def __init__(self):
        self.table_pattern = re.compile(r'^\s*\|.*\|\s*$')
        self.separator_pattern = re.compile(r'^\s*\|[-\s|:]*\|\s*$')
    
    def is_table_row(self, line: str) -> bool:
        """Check if a line is a table row."""
        return bool(self.table_pattern.match(line.strip()))
    
    def is_table_separator(self, line: str) -> bool:
        """Check if a line is a table separator row."""
        return bool(self.separator_pattern.match(line.strip()))
    
    def parse_table_row(self, line: str) -> List[str]:
        """Parse a table row and return list of cell contents."""
        line = line.strip()
        if line.startswith('|'):
            line = line[1:]
        if line.endswith('|'):
            line = line[:-1]
        
        # Split by | and strip whitespace
        cells = [cell.strip() for cell in line.split('|')]
        return cells
    
    def get_column_count(self, table_lines: List[str]) -> int:
        """Get the number of columns in a table."""
        if not table_lines:
            return 0
        
        # Use the first non-separator row to determine column count
        for line in table_lines:
            if not self.is_table_separator(line):
                cells = self.parse_table_row(line)
                return len(cells)
        
        return 0
    
    def extract_tables(self, lines: List[str]) -> List[Tuple[int, int, List[str]]]:
        """Extract all tables from markdown lines.
        
        Returns:
            List of tuples: (start_line, end_line, table_lines)
        """
        tables = []
        current_table = []
        start_line = -1
        
        for i, line in enumerate(lines):
            if self.is_table_row(line):
                if not current_table:
                    start_line = i
                current_table.append(line)
            else:
                if current_table:
                    # End of current table
                    tables.append((start_line, i - 1, current_table))
                    current_table = []
                    start_line = -1
        
        # Handle table at end of file
        if current_table:
            tables.append((start_line, len(lines) - 1, current_table))
        
        return tables
    
    def can_merge_tables(self, table1: List[str], table2: List[str]) -> bool:
        """Check if two tables can be merged based on column count."""
        col_count1 = self.get_column_count(table1)
        col_count2 = self.get_column_count(table2)
        
        return col_count1 == col_count2 and col_count1 > 0
    
    def has_header_separator(self, table_lines: List[str]) -> bool:
        """Check if table has a header separator row."""
        if len(table_lines) < 2:
            return False
        return self.is_table_separator(table_lines[1])
    
    def merge_two_tables(self, table1: List[str], table2: List[str]) -> List[str]:
        """Merge two compatible tables."""
        if not self.can_merge_tables(table1, table2):
            raise ValueError("Tables cannot be merged due to different column counts")
        
        merged = []
        
        # Add table1 content
        has_header1 = self.has_header_separator(table1)
        if has_header1:
            # Add header and separator from table1
            merged.extend(table1[:2])
            # Add data rows from table1 (skip header and separator)
            merged.extend(table1[2:])
        else:
            # No header in table1, add all rows
            merged.extend(table1)
        
        # Add table2 content
        has_header2 = self.has_header_separator(table2)
        if has_header2:
            # Skip header and separator from table2, only add data rows
            merged.extend(table2[2:])
        else:
            # No header in table2, add all rows
            merged.extend(table2)
        
        return merged
    
    def find_mergeable_tables(self, tables: List[Tuple[int, int, List[str]]]) -> List[List[int]]:
        """Find groups of consecutive tables that can be merged."""
        if not tables:
            return []
        
        groups = []
        current_group = [0]
        
        for i in range(1, len(tables)):
            prev_table = tables[i-1][2]
            curr_table = tables[i][2]
            prev_end = tables[i-1][1]
            curr_start = tables[i][0]
            
            # Check if tables are consecutive (within 3 lines) and mergeable
            if (curr_start - prev_end <= 3 and 
                self.can_merge_tables(prev_table, curr_table)):
                current_group.append(i)
            else:
                if len(current_group) > 1:
                    groups.append(current_group)
                current_group = [i]
        
        # Add last group if it has multiple tables
        if len(current_group) > 1:
            groups.append(current_group)
        
        return groups
    
    def merge_tables_in_text(self, text: str) -> str:
        """Merge all mergeable tables in the given text."""
        lines = text.split('\n')
        tables = self.extract_tables(lines)
        
        if not tables:
            return text
        
        merge_groups = self.find_mergeable_tables(tables)
        
        if not merge_groups:
            return text
        
        # Process merge groups in reverse order to maintain line indices
        for group in reversed(merge_groups):
            # Merge all tables in this group
            merged_table = tables[group[0]][2]
            
            for i in range(1, len(group)):
                table_idx = group[i]
                next_table = tables[table_idx][2]
                merged_table = self.merge_two_tables(merged_table, next_table)
            
            # Replace the tables in the original text
            first_table_start = tables[group[0]][0]
            last_table_end = tables[group[-1]][1]
            
            # Create new lines array with merged table
            new_lines = (lines[:first_table_start] + 
                        merged_table + 
                        lines[last_table_end + 1:])
            
            lines = new_lines
            
            # Update table positions for remaining operations
            offset = len(merged_table) - (last_table_end - first_table_start + 1)
            for j in range(len(tables)):
                if tables[j][0] > last_table_end:
                    start, end, table_lines = tables[j]
                    tables[j] = (start + offset, end + offset, table_lines)
        
        return '\n'.join(lines)
    
    def process_file(self, input_file: str, output_file: Optional[str] = None) -> None:
        """Process a markdown file and merge split tables."""
        try:
            with open(input_file, 'r', encoding='utf-8') as f:
                content = f.read()
        except FileNotFoundError:
            print(f"Error: File '{input_file}' not found.", file=sys.stderr)
            return
        except Exception as e:
            print(f"Error reading file '{input_file}': {e}", file=sys.stderr)
            return
        
        merged_content = self.merge_tables_in_text(content)
        
        if output_file:
            try:
                with open(output_file, 'w', encoding='utf-8') as f:
                    f.write(merged_content)
                print(f"Merged tables written to '{output_file}'")
            except Exception as e:
                print(f"Error writing to file '{output_file}': {e}", file=sys.stderr)
        else:
            # Print to stdout
            print(merged_content)
    
    def analyze_file(self, input_file: str) -> None:
        """Analyze a markdown file and report on tables found."""
        try:
            with open(input_file, 'r', encoding='utf-8') as f:
                content = f.read()
        except FileNotFoundError:
            print(f"Error: File '{input_file}' not found.", file=sys.stderr)
            return
        except Exception as e:
            print(f"Error reading file '{input_file}': {e}", file=sys.stderr)
            return
        
        lines = content.split('\n')
        tables = self.extract_tables(lines)
        
        print(f"Analysis of '{input_file}':")
        print(f"Found {len(tables)} tables:")
        
        for i, (start, end, table_lines) in enumerate(tables):
            col_count = self.get_column_count(table_lines)
            has_header = self.has_header_separator(table_lines)
            print(f"  Table {i+1}: Lines {start+1}-{end+1}, {col_count} columns, "
                  f"{'with header' if has_header else 'no header'}")
        
        merge_groups = self.find_mergeable_tables(tables)
        if merge_groups:
            print(f"\nFound {len(merge_groups)} mergeable groups:")
            for i, group in enumerate(merge_groups):
                table_nums = [str(j+1) for j in group]
                print(f"  Group {i+1}: Tables {', '.join(table_nums)} can be merged")
        else:
            print("\nNo mergeable table groups found.")


def main():
    """Main function for command-line usage."""
    parser = argparse.ArgumentParser(
        description="Merge split markdown tables from PDF conversion",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Analyze tables in a file
  python markdown_table_merger.py -a input.md
  
  # Merge tables and save to new file
  python markdown_table_merger.py -i input.md -o output.md
  
  # Merge tables and print to stdout
  python markdown_table_merger.py -i input.md
        """
    )
    
    parser.add_argument('-i', '--input', required=True,
                       help='Input markdown file')
    parser.add_argument('-o', '--output',
                       help='Output file (if not specified, prints to stdout)')
    parser.add_argument('-a', '--analyze', action='store_true',
                       help='Only analyze the file without merging')
    
    args = parser.parse_args()
    
    merger = MarkdownTableMerger()
    
    if args.analyze:
        merger.analyze_file(args.input)
    else:
        merger.process_file(args.input, args.output)


if __name__ == '__main__':
    main()