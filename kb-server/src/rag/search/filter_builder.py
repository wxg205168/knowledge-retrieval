# -*- coding: utf-8 -*-
from __future__ import annotations

import re
from typing import List, Optional, Dict, Any

from commons import logs
from .models import Filters


class FilterBuilder:
    @staticmethod
    def toExpr(filters: Optional[Filters], level: str) -> Optional[str]:
        if not filters:
            return None
        parts: List[str] = []
        level = (level or "").strip().lower()
        milvus_filter = FilterBuilder._sanitize_milvus_filter(filters.milvus_filter)
        if milvus_filter:
            parts.append(milvus_filter)
        id_field_map = {"chunk": "chunk_id", "segment": "segment_id", "qa": "qa_id"}
        id_field = id_field_map.get(level, "chunk_id")

        # IDs
        if filters.ids:
            quoted = ",".join([f'"{str(x)}"' for x in filters.ids if str(x)])
            if quoted:
                parts.append(f'{id_field} in [{quoted}]')

        # Tags (Milvus array field)
        if filters.tags:
            tag_exprs: List[str] = []
            for t in filters.tags:
                s = str(t)
                if not s:
                    continue
                # Use Milvus array predicate for exact element match
                tag_exprs.append(f"array_contains(tags, '{s}')")
            if tag_exprs:
                parts.append("(" + " or ".join(tag_exprs) + ")")

        # Metadata (Milvus JSON accessor syntax: metadata('a')('b') == 'value')
        if filters.metadata:
            meta_exprs: List[str] = []
            for k, v in filters.metadata.items():
                if k is None or str(k).strip() == "":
                    continue
                key_path = str(k)
                parts_keys = [p for p in key_path.split(".") if p != ""]
                meta_accessor = "".join([f"metadata('{p}')" for p in parts_keys])
                # list-like -> IN expression
                if isinstance(v, (list, tuple, set)):
                    vals = [str(x) for x in v if str(x)]
                    if not vals:
                        continue
                    quoted = ",".join([f"'{s}'" for s in vals])
                    meta_exprs.append(f"{meta_accessor} in [{quoted}]")
                else:
                    s = str(v)
                    if not s:
                        continue
                    meta_exprs.append(f"{meta_accessor} == '{s}'")
            if meta_exprs:
                # combine metadata conditions with AND (all must match)
                parts.append("(" + " and ".join(meta_exprs) + ")")

        # Date range
        if filters.date_range:
            dr = filters.date_range
            field = dr.field or "created_at"
            gte = dr.gte
            lte = dr.lte
            if gte:
                parts.append(f'{field} >= "{gte}"')
            if lte:
                parts.append(f'{field} <= "{lte}"')

        if not parts:
            return None
        expr = " and ".join(parts)
        # logs.info(f"FilterBuilder.toExpr -> expr={expr}")
        return expr
 
    @staticmethod
    def _sanitize_milvus_filter(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        expr = re.sub(r"\s+", " ", value.strip())
        if not expr:
            return None
        if len(expr) > 4096:
            logs.warn(f"Milvus filter expression exceeds length limit: {len(expr)} > 4096")
            return None
        if re.search(r"(;|/\*|\*/|import|export)", expr, flags=re.IGNORECASE):
            logs.warn(f"Milvus filter contains forbidden SQL syntax: {expr}")
            return None
        if re.search(r"\b(drop|delete|insert|update|create|alter|truncate)\b", expr, flags=re.IGNORECASE):
            logs.warn(f"Milvus filter contains dangerous SQL keywords: {expr}")
            return None
        if not (expr.startswith("(") and expr.endswith(")")):
            expr = f"({expr})"
        return expr

    @staticmethod
    def build_expr_filter(expr: Optional[str]) -> Optional[Filters]:
        """
        Build a Filters object from a raw Milvus filter expression string.

        Returns a Filters with milvus_filter set to the sanitized expression,
        or None if the input is empty or failed sanitation.
        """
        if not expr:
            return None
        milvus_expr = FilterBuilder._sanitize_milvus_filter(expr)
        if not milvus_expr:
            return None
        f = Filters()
        f.milvus_filter = milvus_expr
        return f

    @staticmethod
    def build_filename_filter(filenames: List[str]) -> Optional[Filters]:
        """
        Build a Filter for matching documents by filename.
        
        For each filename, generate variants with different extensions:
        - no extension
        - .docx, .doc, .pdf, .md, .txt
        
        Files are combined with OR relationship.
        
        Args:
            filenames: List of filenames to match (with or without extension)
            
        Returns:
            A Filters object with milvus_filter set, or None if filenames is empty
        """
        if not filenames:
            return None
        
        extensions = ["", ".docx", ".doc", ".pdf", ".md", ".xlsx", ".txt"]
        filename_conditions: List[str] = []
        
        for filename in filenames:
            if not filename or not str(filename).strip():
                continue
            
            base_filename = str(filename).strip()
            # Remove extension if present to get base name
            for ext in [".docx", ".doc", ".pdf", ".md", ".xlsx", ".txt"]:
                if base_filename.lower().endswith(ext):
                    base_filename = base_filename[:-len(ext)]
                    break
            
            # Generate all variants for this filename
            file_variants = [base_filename]
            for ext in extensions[1:]:  # Skip empty string as we already have base
                file_variants.append(f"{base_filename}{ext}")
            
            # Create OR condition for this file's variants
            # Use Milvus JSON accessor syntax for JSON field: metadata['filename']
            variant_conditions = [f"metadata['filename'] == '{variant}'" for variant in file_variants]
            filename_conditions.append("(" + " or ".join(variant_conditions) + ")")
        
        if not filename_conditions:
            return None
        
        # Combine all files with OR
        milvus_expr = "(" + " or ".join(filename_conditions) + ")"
        
        result = Filters()
        result.milvus_filter = milvus_expr
        return result

    @staticmethod
    def build_filters_from_filenames_and_tags(filenames: Optional[List[str]] = None, tags: Optional[List[str]] = None) -> Optional[Filters]:
        """
        Build a Filters object using exact filename matches and optional tags.

        - filenames: list of filenames (exact match against metadata['filename']).
        - tags: optional list of tags to set on the Filters.

        Returns Filters when any condition is produced, otherwise None.
        """
        if not filenames and not tags:
            return None

        filename_conditions: List[str] = []
        for filename in (filenames or []):
            if not filename or not str(filename).strip():
                continue
            name = str(filename).strip()
            filename_conditions.append(f"metadata['filename'] == '{name}'")

        milvus_expr = None
        if filename_conditions:
            milvus_expr = "(" + " or ".join(filename_conditions) + ")"

        combined = Filters()
        if milvus_expr:
            combined.milvus_filter = milvus_expr
        if tags:
            combined.tags = list(tags)

        if not getattr(combined, "milvus_filter", None) and not getattr(combined, "tags", None):
            return None

        return combined

    @staticmethod
    def toESFilter(filters: Optional[Filters]) -> Optional[Dict[str, Any]]:
        """
        Build Elasticsearch query DSL from Filters object.
        
        Args:
            filters: Filters object containing filter conditions
        
        Returns:
            Elasticsearch query DSL dict or None
        """
        if not filters:
            return None
        
        must_clauses = []
        
        # Handle tags filter
        if filters.tags:
            must_clauses.append({"terms": {"tags": filters.tags}})
        
        # Handle metadata filename filter (if present in milvus_filter)
        if hasattr(filters, "milvus_filter") and filters.milvus_filter:
            # Parse milvus filter expression and convert to ES query
            # This is a simplified conversion - you may need to enhance based on actual filter format
            filter_expr = str(filters.milvus_filter)
            
            # Support simple array_contains(tags,'x') expressions (AND semantics)
            if "array_contains" in filter_expr and "tags" in filter_expr:
                # extract tag values (support single and double quotes)
                tag_patterns = re.findall(r"array_contains\(\s*tags\s*,\s*'([^']+)'\s*\)", filter_expr)
                tag_patterns += re.findall(r'array_contains\(\s*tags\s*,\s*"([^"]+)"\s*\)', filter_expr)
                for t in tag_patterns:
                    must_clauses.append({"term": {"tags": t}})
            # Example: metadata["filename"] == "file.txt" or metadata['filename'] == 'file.txt'
            if "metadata[" in filter_expr and "filename" in filter_expr:
                # Extract filename patterns from filter expression
                filename_patterns = re.findall(r'metadata\["filename"\]\s*==\s*"([^"]+)"', filter_expr)
                filename_patterns = filename_patterns or re.findall(r"metadata\['filename'\]\s*==\s*'([^']+)'", filter_expr)
                if filename_patterns:
                    should_clauses = []
                    for pattern in filename_patterns:
                        should_clauses.append({"term": {"metadata.filename.keyword": pattern}})
                    if should_clauses:
                        must_clauses.append({"bool": {"should": should_clauses, "minimum_should_match": 1}})
        
        if not must_clauses:
            return None
        
        return {"bool": {"must": must_clauses}}