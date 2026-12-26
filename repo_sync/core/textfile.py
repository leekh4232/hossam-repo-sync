"""글 파일을 풀어 고친 뒤 원래 모양(인코딩, BOM, 줄바꿈)대로 되돌려 적는다. 충돌 화면의 직접 편집이 쓴다."""
from __future__ import annotations

import codecs
import re
from collections import Counter
from difflib import SequenceMatcher

# 화면(QPlainTextEdit)이 줄을 나누는 글자들. 화면에서는 모두 \n 으로 보인다
_ENDING = re.compile("\r\n|[\r\n\u2029]")
_MARKERS = ("<<<<<<<", "|||||||", "=======", ">>>>>>>")


def decode(data: bytes) -> tuple[str, str] | None:
    """(글, 인코딩). 그 인코딩으로 다시 적어 같은 바이트가 되는 것만 받고, 없으면 None."""
    for encoding in ["utf-8-sig"] if data.startswith(codecs.BOM_UTF8) else ["utf-8", "cp949"]:
        try:
            text = data.decode(encoding)
            if text.encode(encoding) == data:
                return text, encoding
        except UnicodeError:
            pass
    return None


def shown(text: str) -> str:
    return _ENDING.sub("\n", text)


def with_endings(original: str, text: str) -> str:
    """고친 글 text 의 줄바꿈을 original 에 맞춘다. 줄바꿈이 섞인 파일이면 고치지 않은 줄은 그 줄의 것을 지킨다."""
    old = _ENDING.split(original)
    # git 은 CRLF 파일에도 충돌 표시 줄을 LF 로 넣을 때가 있어, 그 줄의 줄바꿈은 파일의 것으로 치지 않는다
    ends = [None if line.startswith(_MARKERS) else end for line, end in zip(old, _ENDING.findall(original))]
    count = Counter(filter(None, ends))
    usual = count.most_common(1)[0][0] if count else "\n"
    lines = shown(text).split("\n")
    if len(count) <= 1:
        return usual.join(lines)
    kept = {}
    for a, b, size in SequenceMatcher(None, old, lines).get_matching_blocks():
        kept.update((b + i, ends[a + i]) for i in range(size) if a + i < len(ends) and ends[a + i])
    out, end = [], usual
    for i, line in enumerate(lines[:-1]):
        end = kept.get(i, end)  # 새로 쓴 줄은 바로 윗줄을 따른다
        out.append(line + end)
    return "".join(out) + lines[-1]
