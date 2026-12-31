"""UK CMC 的解析占位。

仓库目录名是 UK-CMC，OneDrive 还没接通。
这里不调用 CMC 的 EU/HK 还原。等文件名规则确认后，只改这个模块。
"""


def parse_uk_cmc(record):
    del record
    return [], [], ["uk_cmc_not_connected"]
