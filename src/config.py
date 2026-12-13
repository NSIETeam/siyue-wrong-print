"""统一配置：路径、常量、阈值（消灭硬编码）"""
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent

# 源 PDF 常量（与 r4 模板一致）
SRC_X0, SRC_X1 = 55, 534
SCALE = 403 / (SRC_X1 - SRC_X0)  # ≈ 0.8413

# 模板容量（r4 固定值）
C_DOUBLE = 196  # pt
C_SINGLE = 386  # pt

# 模板几何（r4 常量）
W, H = 595, 842
BLUE = (0.08, 0.26, 0.52)
RULED = (0.85, 0.85, 0.85)
FILL = (0.25, 0.25, 0.25)
L, R, T, B = 26, 26, 30, 30
COL_L_X0, COL_L_X1 = 26, 150
COL_R_X0, COL_R_X1 = 166, 569
GUTTER_LINE_X = 158
SINGLE_DIV = 450
DOUBLE_DIV_OFF = 220
PAD = 4

# 题号识别正则
RE_NUM = r"^(\d{1,2})\s*[.．、](?!\d)"
RE_PRE = r"^(例|练|测)\s*(\d{1,2})\s*[.．、]?"
RE_BARE = r"^\s*\d{1,2}\s*[.．、]?\s*$"
RE_SEC = r"^[一二三四五六七八九十]+\s*[．.、]\s*(选择题|填空题|解答题|计算题|判断题)"
RE_ANS = r"参考答案|试题解析"
RE_TRAIN = r"限时训练|课后测试|课堂检测"
RE_HEADER_STYLE = r"思跃培优|教研室|^\d{4}\s*[·．.]|^·\s*\d+\s*·|^\d{4}\s*秋季|^·\s*\d"
RE_PAGE_NUM = r"^\s*\d{1,3}\s*$"
# E3-03C1：组卷类页脚「第N页（共M页）」（A/B 语料实测形态；配合底部 15% 位置约束使用，
# 防止误杀正文中引用页码的题干——答案区/正文内容行即使落在底部也不匹配此精确模式）
RE_PAGE_FOOTER = r"^\s*第\s*\d+\s*页\s*（\s*共\s*\d+\s*页\s*）\s*$"

# 数据目录
DATA_DIR = PROJECT_ROOT / "data"
ASSETS_DIR = DATA_DIR / "assets"

# 压缩参数
PDF_SAVE_OPTS = dict(garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True)
