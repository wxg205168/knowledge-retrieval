import hashlib
import re


def clean_string(input_str: str):
    # 首先替换不可见字符为一个空格
    step1 = re.sub(r'[\s\u200B-\u200D\uFEFF]', ' ', input_str)
    # 然后替换多个连续空格为一个空格
    step2 = re.sub(r'\s{2,}', ' ', step1)
    # 去掉字符串两端的空格
    return step2.strip()


def unquoted_str(input_str):
    return input_str.strip("'").strip('"')


def quoted_str(input_str):
    return f'"{input_str}"' if input_str[0] not in ['"', "'"] and input_str[-1] not in ['"', "'"] else input_str
    #return f"'{input_str}'" if input_str[0] not in ["'", '"'] and input_str[-1] not in ["'", '"'] else input_str

def unicode_2_str(s:str):
    """
    把不带前导符r的unicode字符串转换成普通易理解的字符串”默认“，同时也适配传入标准的字符串
    """
    ret = s
    if "\\u" in s:
        ret = (r'' + s).encode().decode('unicode_escape')
        return ret
    return ret

def string_to_md5(string, encoding='utf-8'):
    # 创建一个 MD5 对象
    md5 = hashlib.md5()
    # 将字符串编码为字节并计算 MD5 摘要
    md5.update(string.encode(encoding))
    # 获取 MD5 摘要的十六进制表示
    md5_digest = md5.hexdigest()
    return md5_digest

def find_min_and_max_heading_levels(markdown_text):
    """
    返回 Markdown 中所有标题的最小（最浅）和最大（最深）层级。
    """
    pattern = re.compile(r'^#{1,}\s+(.+)$', re.MULTILINE)
    levels = []

    for match in pattern.finditer(markdown_text):
        level = len(match.group(0).split()[0])
        levels.append(level)

    if not levels:
        return None, None

    return min(levels), max(levels)

def ellipsis_str(text, count=20):
    if not text: return ""
    return f"{text[:count]}..."

def escape_text(text: str) -> str:
    ret= text.replace("\\", "\\\\")\
        .replace("'", "\\'")\
        .replace('"', '\\"')\
        .replace("\r\n", "\\r\\n")\
        .replace("\n", "\\n")
    return ret

def unescape_text(text: str) -> str:
    ret= text.replace("\\r\\n", "\r\n")\
        .replace("\\n", "\n")\
        .replace("\\'", "'")\
        .replace('\\"', '"')\
        .replace("\\\\", "\\")
    return ret

if __name__=="__main__":
    # print(unquoted_str("'aa'"))
    input_str="'abc'"
    print(quoted_str(input_str))
