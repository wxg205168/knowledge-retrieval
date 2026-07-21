import re
from typing import Dict, List

"""
被搜索的节点实体
"""


class FilterSectionEntry:

    def __init__(self, id: str = None, data: str = None, parent_id: str = None, level: int = None):
        self.id = id  # 节点ID，为uuid
        self.data = data  # 节点包含的数据
        self.parent_id = parent_id  # 父节点id,顶层节点为''
        self.level = level  # 节点层级，顶层为1,下一层加1

    def __repr__(self):
        return f'FilterSectionEntry[id={self.id},data={self.data},parent_id={self.parent_id},level={self.level}]'


"""
通用搜索类
filtered方法
传入待搜索的所有节点（比如整个目录列表）和过滤表达式（支持**表示支持多级匹配，*表示0或多个字符匹配），返回过滤后的末尾（叶子）节点列表
支持的模式：
    /aa/bb/**/c*
    /aa/bb/**/*c
    /aa/bb/**/*c*
    如果要匹配正常的‘*’，‘/’字符 前面加‘\’转义 如/aa/bb/**/\*c* ,‘\*c*’第一个‘*’不表示通配符，
    ‘\’字符目前只识别‘\*’、‘\/’这两种转义情况，其他情况按正常的‘\’字符处理 
"""


class HeadingSearchMgr:

    @staticmethod
    def filtered(node_list: List[FilterSectionEntry], expressions: List[str]) -> List[FilterSectionEntry]:
        """
        param: node_list 待过滤的所有目录节点（包括根和所有每个路径上的节点）
        param: expressions 过滤表达式列表（如果为多个，则将每个表达式过滤的列表取并集去重）
        return 返回过滤后得到的末尾节点列表
        """

        assert all(isinstance(x, FilterSectionEntry) for x in node_list), "所有节点都必须是FilterSectionEntry类型"
        assert all(isinstance(x.data, str) for x in node_list), "所有节点的data属性都必须是str类型"

        def deduplication_result_node_list(node_list: List[FilterSectionEntry]) -> List[FilterSectionEntry]:
            node_id_model_dict: Dict[str, FilterSectionEntry] = {}
            for node in node_list:
                if not node_id_model_dict.get(node.id):
                    node_id_model_dict[node.id] = node
            return list(node_id_model_dict.values())

        def get_root_node(node_list: List[FilterSectionEntry]) -> List[FilterSectionEntry]:
            return [node for node in node_list if node.parent_id == '']

        def find_next_nodes(id: str, node_list: List[FilterSectionEntry]) -> List[FilterSectionEntry]:
            return [node for node in node_list if node.parent_id != '' and id == node.parent_id]

        def match_curr_node_normal(expr: str, curr_node_data: str) -> bool:

            if '*' in expr:
                need_regex_match, expr = check_and_replace_special_str(expr)
                if need_regex_match:
                    if re.match(f'^{expr}$', curr_node_data):
                        return True
                else:
                    if curr_node_data == expr:
                        return True
            else:
                if curr_node_data == expr:
                    return True
            return False

        def get_multi_match_end_expr(expr_path_list: List[str], expr_pos: int):
            for i, expr_path in enumerate(expr_path_list):
                if i > expr_pos and '**' not in expr_path:
                    return i, expr_path
            return None, None

        def fillinto_all_leaf_of_curr_node(curr_node: FilterSectionEntry, node_list: List[FilterSectionEntry],
                                           leaf_nodes_of_curr_node: List[FilterSectionEntry]):
            chilrens_of_curr_node_list = []
            for node in node_list:
                if node.parent_id != '' and node.parent_id == curr_node.id:
                    chilrens_of_curr_node_list.append(node)

            if not chilrens_of_curr_node_list:
                leaf_nodes_of_curr_node.append(curr_node)
            else:
                for chilren in chilrens_of_curr_node_list:
                    fillinto_all_leaf_of_curr_node(chilren, node_list, leaf_nodes_of_curr_node)

        def split_expr_full_path(ss):
            """
            自定义拆分方法处理‘/’ 会被当成分隔符的情况，可以写成‘\/’ 这样就能保留斜杠
            """
            assert ss.startswith('/'), "过滤表达式必须以‘/’开头"
            assert re.match('(/\*{2}|\*|[^*]?(\*[^*]+)+\*?|[^*]+)+$',
                            ss), "过滤表达式必须是‘/xx/**/*bb*’这种格式，‘**’代表任意多层级匹配，‘*’代表单层级任意多个字符"

            expr_lis = []
            expr_pth = ''
            find_start = False
            for i, s in enumerate(ss):
                if s == '/' and not (i - 1 > 0 and ss[i - 1] == '\\'):
                    if find_start:
                        expr_lis.append(expr_pth.replace('\\/', '/'))
                        expr_pth = ''
                    find_start = True

                else:
                    if find_start:
                        expr_pth += s
                        if i == len(ss) - 1:
                            expr_lis.append(expr_pth.replace('\\/', '/'))
            return expr_lis

        def check_and_replace_special_str(expr):
            # 目前只处理*字符
            n_ss = ''
            need_replace = False
            need_regex_match = False
            need_replace2 = False
            expr_len = len(expr)
            for i, s in enumerate(expr):
                if s == '*':
                    if i - 1 >= 0 and expr[i - 1] == '\\':
                        need_replace = True
                        n_ss += s
                    else:
                        need_regex_match = True
                        n_ss += '.*'
                elif s == '\\' and not (i + 1 < expr_len and expr[i + 1] == '*'):
                    need_replace2 = True
                    n_ss += s
                else:
                    n_ss += s
            if not need_regex_match and need_replace:
                n_ss = n_ss.replace('\\*', '*')
            if need_regex_match and need_replace2:
                n_ss = n_ss.replace('\\', '\\\\')
            return need_regex_match, n_ss

        def match_node(curr_node_list: List[FilterSectionEntry], expr_path_list: List[str], expr_pos: int,
                       node_list: List[FilterSectionEntry], result_list: [FilterSectionEntry],
                       is_multi_match: bool = False):

            expr: str = expr_path_list[expr_pos]
            expr_end_pos: int = len(expr_path_list) - 1

            for curr_node in curr_node_list:
                if expr == '**':
                    multi_match_end_pos, multi_match_end_expr = get_multi_match_end_expr(expr_path_list, expr_pos)
                    if multi_match_end_pos:
                        if match_curr_node_normal(multi_match_end_expr, curr_node.data):
                            result_list.append(curr_node)
                        next_node_list: List[FilterSectionEntry] = find_next_nodes(curr_node.id, node_list)
                        next_node_list.append(curr_node)
                        if next_node_list:
                            match_node(next_node_list, expr_path_list, multi_match_end_pos, node_list, result_list,
                                       is_multi_match=True)
                    else:
                        leaf_nodes_of_curr_node_list: List[FilterSectionEntry] = []
                        fillinto_all_leaf_of_curr_node(curr_node, node_list, leaf_nodes_of_curr_node_list)
                        result_list.extend(leaf_nodes_of_curr_node_list)
                else:
                    if is_multi_match:
                        if match_curr_node_normal(expr, curr_node.data):
                            is_multi_match = False
                            if expr_pos == expr_end_pos:
                                result_list.append(curr_node)
                                continue
                            expr_pos += 1
                        next_node_list: List[FilterSectionEntry] = find_next_nodes(curr_node.id, node_list)
                        if next_node_list:
                            match_node(next_node_list, expr_path_list, expr_pos, node_list, result_list,
                                       is_multi_match)
                    else:
                        if match_curr_node_normal(expr, curr_node.data):
                            if expr_pos == expr_end_pos:
                                result_list.append(curr_node)
                                continue
                            next_node_list: List[FilterSectionEntry] = find_next_nodes(curr_node.id, node_list)
                            if next_node_list:
                                match_node(next_node_list, expr_path_list, expr_pos + 1, node_list, result_list)

        result_list: List[FilterSectionEntry] = []
        for expr_full_path in expressions:
            expr_path_list: List[str] = split_expr_full_path(expr_full_path)

            root_list: List[FilterSectionEntry] = get_root_node(node_list)
            assert root_list, '根节点没找到，请查看是否存在parent_id为空串的节点'

            match_node(root_list, expr_path_list, 0, node_list, result_list)

        result_list = deduplication_result_node_list(result_list)
        return result_list



