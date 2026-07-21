#!/usr/bin/env python3
"""
HTML to Markdown Table Converter

This script converts HTML tables in markdown files to markdown table format.
It handles complex table structures including colspan, rowspan, and nested content.
"""

import re
import argparse
from typing import List, Dict, Tuple
from bs4 import BeautifulSoup, Tag
import sys


class HTMLToMarkdownTableConverter:
    def __init__(self):
        self.html_table_pattern = re.compile(
            r'<table[^>]*>.*?</table>', 
            re.DOTALL | re.IGNORECASE
        )
    
    def extract_html_tables(self, content: str) -> List[Tuple[str, int, int]]:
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
    
    def parse_html_table(self, html_table: str) -> List[List[str]]:
        """
        Parse HTML table into a 2D list of cell contents.
        Handles colspan and rowspan by duplicating content across merged cells.
        """
        soup = BeautifulSoup(html_table, 'html.parser')
        table = soup.find('table')
        
        if not table:
            return []
        
        # Use the improved rowspan/colspan handling
        rows = self.handle_rowspan(soup, [])
        
        return rows
    
    def extract_cell_text(self, cell: Tag) -> str:
        """
        Extract text from a table cell, preserving some formatting.
        """
        # Handle line breaks
        for br in cell.find_all('br'):
            br.replace_with('<br>')
        
        # Get text content
        text = cell.get_text(separator=' ', strip=True)
        
        # Clean up extra whitespace
        text = re.sub(r'\s+', ' ', text)
        
        return text.strip()
    
    def handle_rowspan(self, soup: BeautifulSoup, rows: List[List[str]]) -> List[List[str]]:
        """
        Handle rowspan by expanding content to subsequent rows.
        Properly handles cell positioning with rowspan and colspan.
        """
        table = soup.find('table')
        if not table:
            return rows
        
        # Get all tr elements
        trs = table.find_all('tr')
        
        if not trs:
            return rows
        
        # Create a matrix to track which cells are occupied
        max_rows = len(trs)
        max_cols = 0
        
        # First pass: determine the maximum number of columns
        for tr in trs:
            col_count = 0
            for cell in tr.find_all(['td', 'th']):
                colspan = int(cell.get('colspan', 1))
                col_count += colspan
            max_cols = max(max_cols, col_count)
        
        # Create a matrix to represent the final table structure
        table_matrix = [['' for _ in range(max_cols)] for _ in range(max_rows)]
        
        # Track which cells are occupied by rowspan/colspan
        occupied = [[False for _ in range(max_cols)] for _ in range(max_rows)]
        
        # Second pass: fill the matrix
        for row_idx, tr in enumerate(trs):
            col_idx = 0
            
            for cell in tr.find_all(['td', 'th']):
                # Find the next available column in this row
                while col_idx < max_cols and occupied[row_idx][col_idx]:
                    col_idx += 1
                
                if col_idx >= max_cols:
                    break
                
                # Get cell properties
                rowspan = int(cell.get('rowspan', 1))
                colspan = int(cell.get('colspan', 1))
                cell_content = self.extract_cell_text(cell)
                
                # Fill the matrix for this cell and its span
                for r in range(rowspan):
                    for c in range(colspan):
                        if (row_idx + r < max_rows and
                            col_idx + c < max_cols):
                            table_matrix[row_idx + r][col_idx + c] = cell_content
                            occupied[row_idx + r][col_idx + c] = True
                
                col_idx += colspan
        
        # Convert matrix back to list of lists, removing empty trailing columns
        result_rows = []
        for row in table_matrix:
            # Remove trailing empty cells
            while row and not row[-1].strip():
                row.pop()
            result_rows.append(row)
        
        return result_rows
    
    def normalize_table_structure(self, rows: List[List[str]]) -> List[List[str]]:
        """
        Normalize table structure by ensuring all rows have the same number of columns.
        """
        if not rows:
            return rows
        
        # Find the maximum number of columns
        max_cols = max(len(row) for row in rows)
        
        # Pad shorter rows with empty cells
        normalized_rows = []
        for row in rows:
            normalized_row = row[:]
            while len(normalized_row) < max_cols:
                normalized_row.append('')
            normalized_rows.append(normalized_row)
        
        return normalized_rows
    
    def convert_to_markdown_table(self, rows: List[List[str]]) -> str:
        """
        Convert 2D list of cell contents to markdown table format.
        """
        if not rows:
            return ""
        
        # Normalize table structure
        rows = self.normalize_table_structure(rows)
        
        if not rows:
            return ""
        
        markdown_lines = []
        
        # Add header row
        header_row = "| " + " | ".join(self.escape_markdown_cell(cell) for cell in rows[0]) + " |"
        markdown_lines.append(header_row)
        
        # Add separator row
        num_cols = len(rows[0])
        separator_row = "|" + "|".join("-------" for _ in range(num_cols)) + "|"
        markdown_lines.append(separator_row)
        
        # Add data rows
        for row in rows[1:]:
            data_row = "| " + " | ".join(self.escape_markdown_cell(cell) for cell in row) + " |"
            markdown_lines.append(data_row)
        
        return "\n".join(markdown_lines)
    
    def escape_markdown_cell(self, cell_content: str) -> str:
        """
        Escape special markdown characters in cell content.
        """
        # Replace pipe characters that could break table structure
        cell_content = cell_content.replace('|', '\\|')
        
        # Handle line breaks
        cell_content = cell_content.replace('<br>', '<br>')
        
        return cell_content
    
    def convert_file(self, input_path: str, output_path: str = None) -> str:
        """
        Convert HTML tables in a markdown file to markdown tables.
        
        Args:
            input_path: Path to input markdown file
            output_path: Path to output file (optional, prints to stdout if not provided)
            
        Returns:
            Converted content as string
        """
        try:
            with open(input_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception as e:
            print(f"Error reading file {input_path}: {e}", file=sys.stderr)
            return ""
        
        # Find all HTML tables
        html_tables = self.extract_html_tables(content)
        
        if not html_tables:
            print(f"No HTML tables found in {input_path}")
            return content
        
        print(f"Found {len(html_tables)} HTML tables in {input_path}")
        
        # Convert tables from last to first to preserve positions
        converted_content = content
        for i, (table_html, start_pos, end_pos) in enumerate(reversed(html_tables)):
            print(f"Converting table {len(html_tables) - i}...")
            
            # Parse HTML table
            rows = self.parse_html_table(table_html)
            
            if rows:
                # Convert to markdown
                markdown_table = self.convert_to_markdown_table(rows)
                
                # Replace HTML table with markdown table
                converted_content = (
                    converted_content[:start_pos] +
                    markdown_table +
                    converted_content[end_pos:]
                )
                
                print(f"  Converted table with {len(rows)} rows and {len(rows[0]) if rows else 0} columns")
            else:
                print(f"  Warning: Could not parse table {len(html_tables) - i}")
        
        # Save or print result
        if output_path:
            try:
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write(converted_content)
                print(f"Converted content saved to {output_path}")
            except Exception as e:
                print(f"Error writing to {output_path}: {e}", file=sys.stderr)
        
        return converted_content

    def convert_content(self, content: str) -> str:
        """
        Convert HTML tables in a markdown file to markdown tables.

        Args:
            input_path: Path to input markdown file
            output_path: Path to output file (optional, prints to stdout if not provided)

        Returns:
            Converted content as string
        """

        # Find all HTML tables
        html_tables = self.extract_html_tables(content)

        if not html_tables:
            print(f"No HTML tables found")
            return content

        print(f"Found {len(html_tables)} HTML tables")

        # Convert tables from last to first to preserve positions
        converted_content = content
        for i, (table_html, start_pos, end_pos) in enumerate(reversed(html_tables)):
            print(f"Converting table {len(html_tables) - i}...")

            # Parse HTML table
            rows = self.parse_html_table(table_html)

            if rows:
                # Convert to markdown
                markdown_table = self.convert_to_markdown_table(rows)

                # Replace HTML table with markdown table
                converted_content = (
                        converted_content[:start_pos] +
                        markdown_table +
                        converted_content[end_pos:]
                )

                print(f"  Converted table with {len(rows)} rows and {len(rows[0]) if rows else 0} columns")
            else:
                print(f"  Warning: Could not parse table {len(html_tables) - i}")

        return converted_content

    def analyze_file(self, input_path: str):
        """
        Analyze HTML tables in a file without converting.
        """
        try:
            with open(input_path, 'r', encoding='utf-8') as f:
                content = f.read()
        except Exception as e:
            print(f"Error reading file {input_path}: {e}", file=sys.stderr)
            return
        
        # Find all HTML tables
        html_tables = self.extract_html_tables(content)
        
        if not html_tables:
            print(f"No HTML tables found in {input_path}")
            return
        
        print(f"Analysis of '{input_path}':")
        print(f"Found {len(html_tables)} HTML tables:")
        
        for i, (table_html, start_pos, end_pos) in enumerate(html_tables, 1):
            # Find line numbers
            lines_before = content[:start_pos].count('\n')
            lines_after = content[:end_pos].count('\n')
            
            # Parse table structure
            rows = self.parse_html_table(table_html)
            num_rows = len(rows)
            num_cols = len(rows[0]) if rows else 0
            
            print(f"  Table {i}: Lines {lines_before + 1}-{lines_after + 1}, "
                  f"{num_rows} rows, {num_cols} columns")
            
            # Show first few cells as preview
            if rows:
                preview_cells = []
                for r_idx, row in enumerate(rows[:2]):  # First 2 rows
                    for c_idx, cell in enumerate(row[:3]):  # First 3 columns
                        if cell.strip():
                            preview_cells.append(f"[{r_idx},{c_idx}]: {cell[:30]}...")
                if preview_cells:
                    print(f"    Preview: {'; '.join(preview_cells[:3])}")


def main():
    parser = argparse.ArgumentParser(
        description='Convert HTML tables in markdown files to markdown table format',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Analyze HTML tables in a file
  python html_to_markdown_table_converter.py -a input.md
  
  # Convert HTML tables and save to new file
  python html_to_markdown_table_converter.py -i input.md -o output.md
  
  # Convert HTML tables and print to stdout
  python html_to_markdown_table_converter.py -i input.md
        """
    )
    
    parser.add_argument('-i', '--input', required=True,
                       help='Input markdown file with HTML tables')
    parser.add_argument('-o', '--output',
                       help='Output file (if not specified, prints to stdout)')
    parser.add_argument('-a', '--analyze', action='store_true',
                       help='Only analyze the file without converting')
    
    args = parser.parse_args()
    
    converter = HTMLToMarkdownTableConverter()
    
    if args.analyze:
        converter.analyze_file(args.input)
    else:
        converted_content = converter.convert_file(args.input, args.output)
        if not args.output:
            print("=" * 50)
            print("CONVERTED CONTENT:")
            print("=" * 50)
            print(converted_content)


if __name__ == '__main__':
    main()