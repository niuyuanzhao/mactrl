"""Text rules of personal memory: index terms, scope names in a message, private data, prompts that need no lookup."""

from __future__ import annotations

import re
from collections.abc import Iterable

_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD = re.compile(r"[a-z0-9][a-z0-9_+.-]*")
_CJK_RUN = re.compile(f"[{_CJK}]+")
# Characters that carry grammar rather than topic; a run is cut at them before it is split into pairs.
_CJK_STOP = re.compile("[的了是在我你您他她它们这那哪吗呢吧啊呀么嘛就都也还和与及或把被给让要会能可不没有个些再又很太说想看做用到从对为以之其该应]")
_STOPWORDS = frozenset(
    "about after again all also and any are because been before being both but can could did does doing done each few for from "
    "get got had has have here how into its just let like make many may more most much must need new not now off one only other "
    "our out over own please same see should some such than that the their them then there these they thing this those too use "
    "used using very want was way well were what when where which while who why will with without would you your".split()
)

# Words that mean something else in every session. Stored as a name they would match everywhere.
RELATIVE_NAMES = frozenset((
    "this", "here", "current", "local", "default", "user", "owner", "project", "machine", "tool", "audience", "domain",
    "this project", "this machine", "this repo", "this tool", "current project", "current machine", "the user",
    "本机", "本地", "当前", "这个", "这台", "这台机器", "这台电脑", "这个项目", "当前项目", "这个工具", "这个仓库", "这里",
    "用户", "项目", "机器", "工具",
))
# Folder names too common to stand for one project when somebody mentions them.
GENERIC_FOLDERS = frozenset(
    "app apps article build code config data demo desktop dev docs documents downloads draft drafts files home latex lib main "
    "manuscript misc new notebook notebooks notes paper papers project projects repo repos sandbox script scripts source src temp "
    "test tests thesis tmp tools work workspace 代码 文档 论文 项目 测试 新建文件夹".split()
)

_TRIVIAL = re.compile(
    r"^(?:yes|no|ok|okay|sure|thanks|thank you|thx|y|n|yep|nope|yeah|nah|hi|hey|hello|yo|sup|continue|go ahead|do it|proceed|got it|"
    r"cool|nice|great|done|next|lgtm|k|好|好的|行|可以|可|继续|开始|开始吧|知道了|明白|明白的|收到|嗯|嗯嗯|是的|对|没错|谢谢|谢了|进度|进度呢|"
    r"试试|可以试试|同意|通过|没问题|当然没问题)[\s!！?？.,。:;，、~…()\[\]{}<>*&^%$#@+=`'\"-]*$",
    re.IGNORECASE,
)
# Messages Claude Code writes in the user's place: command echoes, notices and reports of background work.
_MACHINE_TEXT = re.compile(r"\s*(?:/|!|<(?:local-command|command-|bash-|task-notification|system-reminder|teammate-message)|\[Request interrupted)")

_SECRET = re.compile(  # \b would miss a key written right after a Chinese character, which also counts as a word character
    r"(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}"
    r"|ya29\.[\w-]{20,}|olp_[A-Za-z0-9]{16,}|xox[abprs]-[\w-]{10,}|eyJ[A-Za-z0-9_-]{16,}(?:\.[A-Za-z0-9_-]*)*)"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:(?<![A-Za-z0-9])(?:password|passwd|secret|api[_-]?key|access[_-]?token|bearer|cookie)\b\s*[:=]\s*[^\s，。；]{8,})"
    r"|(?:密码|口令|令牌|密钥)\s*(?:[:：=]|是|为)\s*[!-~]{6,}"
)
_STUDENT = re.compile(r"(?i)(?:学号|student\s*(?:id|number|no\.?))\W{0,4}[a-z]{0,2}\d{5,}|(?<![A-Za-z0-9])G\d{8}(?!\d)")
_MONEY = re.compile(
    r"(?i)(?:银行卡|卡号|银行账[号户]|account\s*(?:number|no\.?)|routing\s*number|iban)\W{0,6}[a-z]{0,4}\d[\d -]{5,}"
    r"|账[号户]\W{0,4}\d[\d -]{9,}"
    r"|(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])"
)
_CARD = re.compile(r"(?<![\d-])[3-6]\d{3}(?:[ -]?\d{4}){2}[ -]?\d{3,4}(?![\d-])")
_HEALTH = re.compile(r"(?i)确诊|病历|处方药|服用\S{0,8}(?:药|毫克|mg)|diagnosed with|medical record|(?:my|his|her|their) prescription")


def terms(text: str) -> set[str]:
    """Index terms: lower-case words without a plural ``s``, and pairs of neighbouring Chinese or Japanese characters."""
    lowered = text.lower()
    found: set[str] = set()
    for raw in _WORD.findall(lowered):
        word = raw.strip("._+-")
        if len(word) < 3 or word.isdigit() or word in _STOPWORDS:
            continue
        found.add(word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word)
    for run in _CJK_RUN.findall(lowered):
        for piece in _CJK_STOP.split(run):
            found.update(piece[at:at + 2] for at in range(len(piece) - 1))
    return found


def clean_names(names: Iterable[str]) -> list[str]:
    """Names under which a scope may be mentioned: relative words, single characters and two-letter words are dropped."""
    kept: dict[str, str] = {}
    for raw in names:
        name = " ".join(str(raw).split())
        key = name.lower()
        if len(name) < 2 or key in RELATIVE_NAMES or (name.isascii() and len(name) < 3):
            continue
        kept.setdefault(key, name)
    return list(kept.values())


def mentions(name: str, lowered_text: str) -> bool:
    """Whether a lower-cased text contains the name; Latin letters and digits only match as whole words."""
    name = name.lower()
    at = lowered_text.find(name) if name else -1
    while at >= 0:
        before, after = lowered_text[at - 1:at], lowered_text[at + len(name):at + len(name) + 1]
        if not (_joins(name[0], before) or _joins(name[-1], after)):
            return True
        at = lowered_text.find(name, at + 1)
    return False


def _joins(edge: str, neighbour: str) -> bool:
    return bool(neighbour) and edge.isascii() and edge.isalnum() and neighbour.isascii() and (neighbour.isalnum() or neighbour == "_")


def needs_no_lookup(prompt: str) -> bool:
    """Whether a message is an acknowledgement, a command, or text that Claude Code wrote rather than the user."""
    text = prompt.strip()
    return not text or bool(_MACHINE_TEXT.match(text) or _TRIVIAL.match(text))


def private_data(text: str) -> str | None:
    """Name the kind of private data a text contains, or None. Only recognizable patterns are found."""
    if _SECRET.search(text):
        return "a credential"
    if _STUDENT.search(text):
        return "a student record"
    if _MONEY.search(text) or any(_luhn(match[0]) for match in _CARD.finditer(text)):
        return "financial data"
    return "health information" if _HEALTH.search(text) else None


def _luhn(number: str) -> bool:
    digits = [int(char) for char in number if char.isdigit()][::-1]
    return sum(digit if at % 2 == 0 else sum(divmod(2 * digit, 10)) for at, digit in enumerate(digits)) % 10 == 0
