"""可见内容完整性检查（从 e2_p5_visible_check 迁移）"""
import re
import pymupdf
from src.config import COL_R_X0, COL_R_X1


def check_visible_content(pdf_path: str, questions: list, page_map: dict[str, int]) -> dict:
    """检查每道题在最终 PDF 中的可见区域内容。
    返回 {qid: {"pass", "density", "first_ok", "last_ok"}}
    """
    doc = pymupdf.open(pdf_path)
    results = {}
    for q in questions:
        pg_idx = page_map.get(q.qid, -1)
        if pg_idx < 0 or pg_idx >= doc.page_count:
            results[q.qid] = {"pass": False, "density": 0, "first_ok": False, "last_ok": False}
            continue
        pg = doc[pg_idx]
        src = pymupdf.open(q.source_pdf)
        sp = src[q.crop.page_idx]
        lines = []
        for b in sp.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                t = "".join(s["text"] for s in l["spans"]).strip()
                if t and q.crop.y_start <= l["bbox"][1] <= q.crop.y_end:
                    lines.append(t)
        src.close()
        if not lines:
            results[q.qid] = {"pass": True, "density": 0, "first_ok": True, "last_ok": True}
            continue
        first, last = lines[0], lines[-1]
        fp = first[:12].replace(" ", "")
        lp = last[:12].replace(" ", "")
        vt = re.sub(r"\s+", "", pg.get_text("text", clip=pymupdf.Rect(COL_R_X0, 0, COL_R_X1, 842)))
        f_ok = fp in vt if len(fp) > 3 else True
        l_ok = lp in vt if len(lp) > 3 else True
        pix = pg.get_pixmap(dpi=100, clip=pymupdf.Rect(COL_R_X0, 30, COL_R_X1, 812))
        s = pix.samples
        nw = sum(1 for j in range(0, len(s), pix.n) if s[j] < 240)
        density = nw / (pix.width * pix.height) * 100
        results[q.qid] = {"pass": f_ok and l_ok and density > 1.0,
                          "density": round(density, 1), "first_ok": f_ok, "last_ok": l_ok}
    doc.close()
    return results
