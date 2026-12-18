"""文件类型：不同类型的文件按各自的切分规则建索引，改一类的规则不影响另一类。

上传时按原始文件名自动判断；高级管理员可以手动改，改后只重建这一份。以后发现新类型再加。
"""

from pathlib import Path

REGULATION = "regulation"  # 正式制度：通知及所附规章制度，按公文格式切分
HANDBOOK = "handbook"      # 手册指南：手册、办事指南、常见问题等，格式不严格，有问答体
KINDS = {REGULATION: "正式制度", HANDBOOK: "手册指南"}
HANDBOOK_WORDS = ("手册", "指南", "常见问题", "问答")


def guess_kind(filename):
    """按原始文件名判断类型：名字里有手册、指南、常见问题、问答的算手册指南，其余算正式制度。"""
    return HANDBOOK if any(word in Path(filename).stem for word in HANDBOOK_WORDS) else REGULATION


def document_kind(kind, filename):
    """一份文件实际使用的类型：高级管理员设过的用设定值，没设过（库里为空）的按文件名判断。"""
    return kind or guess_kind(filename)
