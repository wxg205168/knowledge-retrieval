#!/usr/bin/env python3
"""markdown_table_cleaner.py
Utility to normalize Markdown tables:
1. collapse header separator dashes to single '-'
2. replace empty cells with '-'
3. strip leading/trailing spaces in table cells (keep internal spaces)
4. collapse multiple blank lines to single (outside code fences)
5. collapse multiple spaces to single outside tables and code fences

Usage:
  python markdown_table_cleaner.py input.md > output.md
  python markdown_table_cleaner.py input.md -o out.md
"""
import argparse
import re
import sys


FENCE_RE = re.compile(r'^(`{3,}|~{3,})(.*)$')


def is_table_line(line: str) -> bool:
    # Line is considered part of a table if it contains at least two pipes
    return line.count('|') >= 2


def is_separator_line(line: str) -> bool:
    # A separator line typically contains only pipes, colons, hyphens and spaces
    return bool(re.match(r'^[\s\|:\-]+$', line))


def normalize_separator_cell(cell: str) -> str:
    s = cell.strip()
    # detect leading/trailing colon for alignment
    has_left = s.startswith(':')
    has_right = s.endswith(':')
    # ensure at least one hyphen present; otherwise keep single '-'
    if '-' in s:
        return (':' if has_left else '') + '-' + (':' if has_right else '')
    return '-'


def process_table_row(line: str) -> str:
    # Split preserving empty cells. Keep leading/trailing pipes.
    # We remove leading/trailing whitespace from each cell and insert '-' for empty.
    parts = line.split('|')
    # parts[0] is before first pipe, parts[-1] after last pipe
    for i in range(1, len(parts) - 1):
        cell = parts[i]
        stripped = cell.strip()
        if stripped == '':
            parts[i] = '-'
        else:
            parts[i] = stripped
    # For first and last, preserve content (they are outside table cell)
    # Reconstruct with pipes and no extra spaces around cells
    return '|' + '|'.join(parts[1:-1]) + ('|' if line.strip().endswith('|') else '')


def process_separator_row(line: str) -> str:
    parts = line.split('|')
    for i in range(1, len(parts) - 1):
        parts[i] = normalize_separator_cell(parts[i])
    return '|' + '|'.join(parts[1:-1]) + ('|' if line.strip().endswith('|') else '')


def clean_markdown(text: str) -> str:
    lines = text.splitlines()
    out_lines = []
    in_fence = False
    fence_marker = None
    in_table_block = False
    table_buffer = []

    def flush_table_buffer():
        nonlocal table_buffer, out_lines
        if not table_buffer:
            return
        # process each line in buffer
        for idx, row in enumerate(table_buffer):
            if is_separator_line(row):
                new = process_separator_row(row)
            else:
                new = process_table_row(row)
            out_lines.append(new)
        table_buffer = []

    for line in lines:
        fence_match = FENCE_RE.match(line)
        if fence_match:
            # toggle fence
            if not in_fence:
                in_fence = True
                fence_marker = fence_match.group(1)
            elif fence_marker and line.startswith(fence_marker):
                in_fence = False
                fence_marker = None
            # flush any table before entering/leaving fence
            if in_table_block:
                flush_table_buffer()
                in_table_block = False
            out_lines.append(line)
            continue

        if in_fence:
            out_lines.append(line)
            continue

        if is_table_line(line):
            # part of a table
            in_table_block = True
            table_buffer.append(line)
            continue
        else:
            if in_table_block:
                flush_table_buffer()
                in_table_block = False

        # Outside tables and code fences:
        # collapse multiple spaces to single
        collapsed = re.sub(r'[ ]{2,}', ' ', line)
        out_lines.append(collapsed)

    # end loop
    if in_table_block:
        flush_table_buffer()

    # Now collapse multiple blank lines to single, but avoid inside fences (we already preserved fences)
    result_lines = []
    blank_count = 0
    for ln in out_lines:
        if ln.strip() == '':
            blank_count += 1
            if blank_count <= 1:
                result_lines.append('')
            # else skip
        else:
            blank_count = 0
            result_lines.append(ln)

    return '\n'.join(result_lines) + ('\n' if text.endswith('\n') else '')


def main():
    parser = argparse.ArgumentParser(description='Normalize markdown tables')
    parser.add_argument('input', nargs='?', help='Input file (default stdin)')
    parser.add_argument('-o', '--output', help='Output file (default stdout)')
    args = parser.parse_args()

    if args.input:
        with open(args.input, 'r', encoding='utf-8') as f:
            src = f.read()
    else:
        src = sys.stdin.read()

    dst = clean_markdown(src)

    if args.output:
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(dst)
    else:
        sys.stdout.write(dst)


if __name__ == '__main__':
    main()