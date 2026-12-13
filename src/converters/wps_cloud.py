#!/usr/bin/env python3
"""WPS 云端 DOCX→PDF 转换模块（E3-03A 整合自 stage01/e1_final_review/e1_auto_v2.py 稳定版）

链路：DOCX → 腾讯云 COS 上传（SHA-256 回读校验）→ 签名 URL →
WPS openapi convert/to/pdf（client_credentials 认证，单次提交）→ 轮询 →
下载 PDF（版本化命名，不覆盖历史）→ COS 受控清理

统一调用接口（入口 C）：
    from src.converters.wps_cloud import convert_docx

    # 真实模式（消耗 WPS 转换额度，密钥从 .env 读取）
    result = convert_docx("讲义.docx")

    # 指定输出与配置
    result = convert_docx("讲义.docx", "data/converted/讲义.pdf",
                          env_path="stage01/e1c3_wps_retest/.env")

    # Mock 模式（测试替身注入，不触网、不耗额度）
    result = convert_docx(docx, cfg=MOCK_CFG, cos_client=..., api_fn=...,
                          token_fn=..., fetch_fn=..., poll_interval=0)

返回结构：
    {
      "ok": bool,                  # 转换是否成功产出 PDF
      "status": str,               # 见下方状态表
      "pdf_path": str,             # 成功时：转换后 PDF 路径
      "pdf_sha256": str,           # 成功时：PDF 内容哈希
      "pdf_bytes": int,
      "error": str,                # 失败原因（URL 已脱敏为 <URL>）
      "task_id": str,              # WPS 任务 ID（恢复模式防重复提交的依据）
      "source": {                  # 原始 DOCX 身份——E3-03B 统一 Question ID 的锚点，
                                   # 避免 Question ID 依赖转换后 PDF 的文件哈希
          "docx_path": str, "docx_name": str,
          "docx_sha256": str, "docx_bytes": int,
      },
      "cos_cleaned": bool | None,  # COS 源文件是否已清理（None=未到清理阶段）
      "elapsed_s": float,
    }

status 状态表：
    success / already_done / recovered          # 三种成功路径
    not_found / config_error                    # 输入与配置
    failed_upload / failed_verify_upload        # COS 上传与回读校验
    failed_auth / failed_submit / failed_submit_network
    wps_task_failed / poll_timeout             # WPS 侧失败（明确失败 / 状态不明但任务已提交）
    needs_manual_check                          # 提交是否被 WPS 接受无法确认 → 已禁止自动
                                                # 重新提交，COS 保留，需人工核实；确认未被
                                                # 接受后 force_resubmit=True 解除重试
    pdf_download_failed                         # 任务成功但下载失败（可恢复）

安全与恢复（继承 E1 稳定版全部机制）：
    - 状态机每步落盘（uploading→uploaded→submitted→pdf_saved→cos_cleaned）
    - 受控清理：仅确认 WPS 不再需要源文件才删；清理失败记 pending_cleanup 不虚报
    - 恢复模式：已有 task_id 的任务只轮询/重新下载，绝不重复提交（防额度浪费）
    - 同一 DOCX（按内容 SHA-256）重复调用 → already_done 直接复用；PDF 文件丢失
      则走恢复模式重新下载，仍不重复提交
    - 异常消息脱敏：URL 一律替换为 <URL>；密钥仅从 .env 读取，不入源码/日志/状态文件

配置（.env 必需键）：WPS_APP_ID / WPS_APP_SECRET / TENCENT_SECRET_ID /
TENCENT_SECRET_KEY / COS_BUCKET / COS_REGION / COS_PREFIX
默认配置路径：项目根 .env（可用 env_path 覆盖）；默认状态文件：data/wps_tasks.json
"""
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from src.config import PROJECT_ROOT, DATA_DIR

WPS_BASE = "https://openapi.wps.cn"
POLL_MAX, POLL_INTERVAL = 20, 3
URL_RE = re.compile(r"https?://\S+")

REQUIRED_KEYS = ["WPS_APP_ID", "WPS_APP_SECRET", "TENCENT_SECRET_ID",
                 "TENCENT_SECRET_KEY", "COS_BUCKET", "COS_REGION", "COS_PREFIX"]
DEFAULT_ENV = PROJECT_ROOT / ".env"
DEFAULT_STATE = DATA_DIR / "wps_tasks.json"
DEFAULT_OUT_DIR = DATA_DIR / "converted"

# Pipeline 内部 stage → 对外 status 映射
_STAGE_TO_STATUS = {
    "failed_upload": "failed_upload",
    "failed_verify_upload": "failed_verify_upload",
    "failed_auth": "failed_auth",
    "failed_submit": "failed_submit",
    "failed_submit_network": "failed_submit_network",
    "poll_timeout_recoverable": "poll_timeout",
    "pdf_download_failed_recoverable": "pdf_download_failed",
}


def safe(obj) -> str:
    """脱敏：隐藏所有 URL。"""
    return URL_RE.sub("<URL>", str(obj))


def load_env(path=None) -> dict:
    """读取 .env 格式配置（仅键值，不校验必需键——由 convert_docx 校验）。"""
    p = Path(path) if path else DEFAULT_ENV
    cfg = {}
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def load_state(path=None) -> dict:
    p = Path(path) if path else DEFAULT_STATE
    return json.loads(p.read_text()) if p.exists() else {}


def save_state(st, path=None):
    p = Path(path) if path else DEFAULT_STATE
    from src.file_state import update_json
    def merge(current):current.update(st)
    update_json(p,merge)


def _sha256_file(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


# ---------------- 默认（真实）实现 ----------------
def real_token(cfg):
    body = urllib.parse.urlencode({"grant_type": "client_credentials",
                                   "client_id": cfg["WPS_APP_ID"],
                                   "client_secret": cfg["WPS_APP_SECRET"]}).encode()
    req = urllib.request.Request(WPS_BASE + "/oauth2/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())["access_token"]


def real_api(token, method, path, json_body=None, timeout=30):
    h = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    data = json.dumps(json_body).encode() if json_body is not None else None
    req = urllib.request.Request(WPS_BASE + path, data=data, headers=h, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read()), round((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read()), round((time.time() - t0) * 1000)
        except Exception:
            return e.code, {}, round((time.time() - t0) * 1000)


def make_cos(cfg):
    from qcloud_cos import CosConfig, CosS3Client
    return CosS3Client(CosConfig(Region=cfg["COS_REGION"], SecretId=cfg["TENCENT_SECRET_ID"],
                                 SecretKey=cfg["TENCENT_SECRET_KEY"], Scheme="https"))


def real_fetch(url, timeout=60):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


# ---------------- 核心流程（自 e1_auto_v2.py 原样迁移，仅状态文件路径参数化） ----------------
class Pipeline:
    def __init__(self, cfg, cos, api_fn, token_fn, state, fetch_fn=real_fetch,
                 poll_interval=POLL_INTERVAL, state_path=None):
        self.cfg, self.cos, self.api, self.token_fn = cfg, cos, api_fn, token_fn
        self.state = state
        self.bucket = cfg["COS_BUCKET"]
        self.fetch = fetch_fn
        self.poll_interval = poll_interval
        self.state_path = Path(state_path) if state_path else DEFAULT_STATE

    def _save(self):
        save_state(self.state, self.state_path)

    # --- 受控清理：仅在源文件确认不再需要时执行 ---
    def cleanup_cos(self, tag, key, reason):
        try:
            self.cos.delete_object(Bucket=self.bucket, Key=key)
            self.state[tag]["cos_cleaned"] = True
            print(f"  [{tag}] COS 对象已清理（{reason}）")
        except Exception as e:
            self.state.setdefault("pending_cleanup", []).append(
                {"tag": tag, "key": key, "reason": reason, "error": safe(e)[:150]})
            self.state[tag]["cos_cleaned"] = False
            print(f"  [{tag}] ⚠️ COS 清理失败（已记录待清理，不虚报成功）: {safe(e)[:100]}")

    def poll_task(self, token, task_id, tag):
        """轮询；返回 ('success', data) / ('failed', data) / ('unknown', None)。不删除任何东西。"""
        for i in range(1, POLL_MAX + 1):
            time.sleep(self.poll_interval)
            try:
                status, data, _ = self.api(token, "GET", f"/v7/developer/weboffice/tasks/{task_id}")
            except Exception as e:
                print(f"  [{tag}] 轮询网络异常（第 {i} 次）: {safe(e)[:100]}")
                continue
            d = data.get("data") or {}
            print(f"  [{tag}] 轮询 {i}: {d.get('status')} {d.get('progress')}%")
            if d.get("status") in ("success", "failed"):
                return d.get("status"), d
        return "unknown", None

    def download_pdf(self, task_data, out_base: Path):
        pdfs = (task_data.get("result") or {}).get("pdfs") or []
        if not pdfs:
            raise RuntimeError("任务成功但无 pdfs")
        url = pdfs[0]["url"].replace("\\u0026", "&")
        raw = self.fetch(url, timeout=60)
        if not raw.startswith(b"%PDF"):
            raise RuntimeError("下载内容非 PDF 头")
        # 版本化命名：不覆盖历史
        out = out_base
        n = 1
        while out.exists():
            out = out_base.with_name(f"{out_base.stem}_{time.strftime('%H%M%S')}_{n}.pdf")
            n += 1
        out.write_bytes(raw)
        return out, len(raw)

    def run_file(self, tag, local: Path, out_base: Path):
        S = self.state.setdefault(tag, {})
        # 已有任务 → 只恢复，不重复提交
        if S.get("task_id") and not S.get("pdf_saved"):
            print(f"  [{tag}] 检测到未完成任务 {S['task_id']} → 恢复模式（只轮询/下载，不重复提交）")
            token = self.token_fn(self.cfg)
            st, d = self.poll_task(token, S["task_id"], tag)
            S["wps_status"] = st
            self._save()
            if st != "success":
                print(f"  [{tag}] 恢复未完成（status={st}），COS 对象保留: {S.get('cos_key')}")
                return False
            try:
                out, size = self.download_pdf(d, out_base)
            except Exception as e:
                S["failed_at"] = "pdf_download"
                S["error"] = safe(e)[:150]
                self._save()
                print(f"  [{tag}] 下载失败（任务成功，COS 保留可再试）: {safe(e)[:100]}")
                return False
            S.update({"pdf_saved": str(out), "pdf_bytes": size})
            self._save()
            self.cleanup_cos(tag, S["cos_key"], "PDF 已落地，源文件不再需要")
            self._save()
            return True

        if S.get("pdf_saved"):
            print(f"  [{tag}] 已完成（PDF: {S['pdf_saved']}），跳过")
            return True

        # 不确定状态保护（E3-03A 安全边界）：提交网络异常或提交中意外中断（无 task_id），
        # 首次请求可能已被 WPS 接受 → 禁止自动重新提交（防重复提交与额度浪费）。
        # COS 对象与状态保留；人工核实确认未被接受后，可用 force_resubmit=True 解除。
        if not S.get("task_id") and S.get("stage") in ("failed_submit_network", "submitting"):
            S["needs_manual_check"] = True
            self._save()
            print(f"  [{tag}] 提交状态不明（stage={S['stage']}，无 task_id）→ 拒绝自动重新提交；"
                  f"COS 对象保留（{S.get('cos_key')}），需人工核实"
                  f"（确认未被接受后 force_resubmit=True 重试）")
            return False

        # 新任务：唯一 key
        run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
        key = f"{self.cfg['COS_PREFIX']}{tag}/{run_id}/{local.name}"
        S.update({"cos_key": key, "stage": "uploading"})
        self._save()
        t0 = time.time()
        # 1. 上传
        data = local.read_bytes()
        try:
            self.cos.put_object(Bucket=self.bucket, Key=key, Body=data, EnableMD5=True)
        except Exception as e:
            S.update({"stage": "failed_upload", "error": safe(e)[:150]})
            self._save()
            return False
        S["stage"] = "uploaded"
        self._save()
        # 2. 回读校验
        try:
            got = self.cos.get_object(Bucket=self.bucket, Key=key)["Body"].get_raw_stream().read()
            if hashlib.sha256(got).hexdigest() != hashlib.sha256(data).hexdigest():
                raise RuntimeError("回读 SHA-256 不一致")
        except Exception as e:
            S.update({"stage": "failed_verify_upload", "error": safe(e)[:150]})
            self._save()
            self.cleanup_cos(tag, key, "上传校验失败，任务未提交，源文件不需要")  # A: 安全清理
            self._save()
            return False
        # 3. 认证
        try:
            token = self.token_fn(self.cfg)
        except Exception as e:
            S.update({"stage": "failed_auth", "error": safe(e)[:150]})
            self._save()
            self.cleanup_cos(tag, key, "认证失败，任务未提交")  # B: 安全清理
            self._save()
            return False
        # 4. 生成签名 URL（内存）
        url = self.cos.get_presigned_url(Method="GET", Bucket=self.bucket, Key=key, Expired=3600)
        # 5. 提交（仅一次）
        S["stage"] = "submitting"
        self._save()
        try:
            status, data, ms = self.api(token, "POST", "/v7/developer/weboffice/office/convert/to/pdf",
                                        {"url": url, "filename": local.name})
        except Exception as e:
            S.update({"stage": "failed_submit_network", "error": safe(e)[:150]})
            self._save()
            # 提交时网络断开：任务是否已被接受不明 → 保留 COS 与状态，人工/恢复处理
            print(f"  [{tag}] 提交网络异常，任务接受状态不明 → COS 保留待查: {safe(e)[:100]}")
            return False
        if status != 200 or data.get("code") != 0:
            S.update({"stage": "failed_submit", "error": f"HTTP{status} code={data.get('code')}"})
            self._save()
            self.cleanup_cos(tag, key, "任务被拒绝，源文件不再需要")  # C: 安全清理
            self._save()
            return False
        task_id = data["data"]["task_id"]
        S.update({"stage": "submitted", "task_id": task_id})
        self._save()
        # 6. 轮询
        st, d = self.poll_task(token, task_id, tag)
        S["wps_status"] = st
        self._save()
        if st == "failed":
            self.cleanup_cos(tag, key, "任务已明确失败，源文件不再需要")
            self._save()
            return False
        if st == "unknown":
            # E: 超时/状态不明 → 保留 COS（WPS 可能仍在转换或需要重读），记录可恢复
            S["stage"] = "poll_timeout_recoverable"
            self._save()
            print(f"  [{tag}] 轮询超时：COS 保留，task_id={task_id} 可恢复重试")
            return False
        # 7. 下载 PDF
        try:
            out, size = self.download_pdf(d, out_base)
        except Exception as e:
            S.update({"stage": "pdf_download_failed_recoverable", "error": safe(e)[:150]})
            self._save()
            print(f"  [{tag}] PDF 下载失败（任务已成功，不重复提交转换；COS 保留，可恢复）")
            return False
        S.update({"stage": "pdf_saved", "pdf_saved": str(out), "pdf_bytes": size,
                  "total_s": round(time.time() - t0, 1)})
        self._save()
        # 8. 清理（失败会记录 pending_cleanup）
        self.cleanup_cos(tag, key, "PDF 已落地，源文件不再需要")
        self._save()
        return True


# ---------------- 统一调用接口 ----------------
def _convert_docx_locked(docx_path, output_pdf=None, *, cfg=None, env_path=None, state_path=None,
                 cos_client=None, api_fn=None, token_fn=None, fetch_fn=None,
                 poll_interval=POLL_INTERVAL, force_resubmit=False) -> dict:
    """DOCX → WPS 云端 → PDF 转换入口（入口 C）。

    真实模式：不传注入参数 → 从 .env 读密钥，真实 COS/WPS 调用（消耗转换额度）。
    Mock 模式：cfg + cos_client/api_fn/token_fn/fetch_fn 注入 → 不触网、不耗额度。
    force_resubmit=True：仅在 needs_manual_check 状态下生效——人工核实首次提交
    未被 WPS 接受后，解除不确定状态封锁、清理旧 COS 对象并重新提交。
    详见模块 docstring 的返回结构与状态表。
    """
    docx = Path(docx_path)
    exists = docx.exists()
    src = {"docx_path": str(docx.resolve()) if exists else str(docx),
           "docx_name": docx.name,
           "docx_sha256": _sha256_file(docx) if exists else "",
           "docx_bytes": docx.stat().st_size if exists else 0}
    result = {"ok": False, "status": "not_found", "pdf_path": "", "pdf_sha256": "",
              "pdf_bytes": 0, "error": "", "task_id": "",
              "source": src, "cos_cleaned": None, "elapsed_s": 0.0}
    if not exists:
        result["error"] = f"文件不存在: {docx}"
        return result

    # 配置解析（Mock 模式直接用传入 cfg，跳过 .env）
    if cfg is None:
        try:
            cfg = load_env(env_path)
        except FileNotFoundError:
            result.update(status="config_error",
                          error=f"配置文件不存在: {env_path or DEFAULT_ENV}（需含键: {REQUIRED_KEYS}）")
            return result
        missing = [k for k in REQUIRED_KEYS if not cfg.get(k)]
        if missing:
            # 只报缺失键名，不回显任何配置值
            result.update(status="config_error",
                          error=f"配置缺少必需项: {missing}（配置文件: {env_path or DEFAULT_ENV}）")
            return result
    if cos_client is None:
        cos_client = make_cos(cfg)
    if api_fn is None:
        api_fn = real_api
    if token_fn is None:
        token_fn = real_token
    if fetch_fn is None:
        fetch_fn = real_fetch

    st_path = Path(state_path) if state_path else DEFAULT_STATE
    state = load_state(st_path)

    # 任务 tag 基于原始 DOCX 内容哈希：同文件重复调用天然幂等，不同文件互不冲突
    tag = f"docx_{src['docx_sha256'][:12]}"
    out_base = Path(output_pdf) if output_pdf else DEFAULT_OUT_DIR / f"{docx.stem}.pdf"
    out_base.parent.mkdir(parents=True, exist_ok=True)

    S0 = state.get(tag, {})
    already_pdf = S0.get("pdf_saved")
    had_open_task = bool(S0.get("task_id")) and not already_pdf
    if already_pdf and not Path(already_pdf).exists():
        # PDF 文件丢失但任务曾成功 → 清除 pdf_saved 走恢复模式（只重新下载，不重复提交）
        del state[tag]["pdf_saved"]
        already_pdf = None
        had_open_task = bool(state[tag].get("task_id"))
        save_state(state, st_path)

    # 人工核实后解除不确定状态封锁（仅 needs_manual_check 状态生效）：
    # 语义 = 人工已确认首次提交未被 WPS 接受，授权清理旧 COS 对象并重新提交
    if force_resubmit and state.get(tag, {}).get("needs_manual_check"):
        S = state[tag]
        old_key = S.pop("cos_key", "")
        for k in ("needs_manual_check", "stage", "task_id", "wps_status",
                  "cos_cleaned", "failed_at", "error"):
            S.pop(k, None)
        save_state(state, st_path)
        print(f"  [{tag}] force_resubmit：人工已核实首次提交未被 WPS 接受，解除封锁")
        if old_key:
            try:
                cos_client.delete_object(Bucket=cfg["COS_BUCKET"], Key=old_key)
                print(f"  [{tag}] 旧 COS 对象已清理")
            except Exception as e:
                state.setdefault("pending_cleanup", []).append(
                    {"tag": tag, "key": old_key,
                     "reason": "force_resubmit 清理旧对象失败", "error": safe(e)[:150]})
                save_state(state, st_path)
                print(f"  [{tag}] ⚠️ 旧 COS 对象清理失败（已记录 pending_cleanup）: {safe(e)[:100]}")

    pipeline = Pipeline(cfg, cos_client, api_fn, token_fn, state,
                        fetch_fn=fetch_fn, poll_interval=poll_interval, state_path=st_path)
    t0 = time.time()
    ok = pipeline.run_file(tag, docx, out_base)
    result["elapsed_s"] = round(time.time() - t0, 1)

    S = state.get(tag, {})
    result["task_id"] = S.get("task_id", "")
    result["cos_cleaned"] = S.get("cos_cleaned")
    if ok:
        pdf = Path(S["pdf_saved"])
        result.update(ok=True, status="success", pdf_path=str(pdf),
                      pdf_bytes=S.get("pdf_bytes") or pdf.stat().st_size,
                      pdf_sha256=_sha256_file(pdf))
        if already_pdf:
            result["status"] = "already_done"
        elif had_open_task:
            result["status"] = "recovered"
    else:
        stage = S.get("stage", "")
        if S.get("needs_manual_check"):
            result.update(status="needs_manual_check",
                          error="任务提交状态不明：首次提交是否被 WPS 接受无法确认，已禁止自动"
                                "重新提交，COS 对象保留。请人工核实：若确认未被接受，使用 "
                                "force_resubmit=True 重新提交；若已被接受，请从 WPS 侧获取 "
                                "task_id 写入状态文件后走恢复模式")
        elif stage == "submitted" and S.get("wps_status") == "failed":
            result.update(status="wps_task_failed", error="WPS 转换任务明确失败（wps_status=failed）")
        else:
            result["status"] = _STAGE_TO_STATUS.get(stage, stage or "unknown")
            result["error"] = S.get("error", "") or (
                f"wps_status={S.get('wps_status')}" if S.get("wps_status") else "")
    return result


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="DOCX → WPS 云端 → PDF 转换（入口 C）")
    ap.add_argument("docx_path", help="DOCX 文件路径")
    ap.add_argument("-o", "--output-pdf", default="", help="输出 PDF 路径（默认 data/converted/<名>.pdf）")
    ap.add_argument("--env", default="", help=".env 配置路径（默认项目根 .env）")
    ap.add_argument("--state", default="", help="任务状态文件路径（默认 data/wps_tasks.json）")
    ap.add_argument("--force-resubmit", action="store_true",
                    help="人工核实首次提交未被 WPS 接受后，解除不确定状态并重新提交")
    args = ap.parse_args(argv)
    r = convert_docx(args.docx_path, args.output_pdf or None,
                     env_path=args.env or None, state_path=args.state or None,
                     force_resubmit=args.force_resubmit)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r["ok"] else 1)


def convert_docx(docx_path, output_pdf=None, *, cfg=None, env_path=None, state_path=None,
                 cos_client=None, api_fn=None, token_fn=None, fetch_fn=None,
                 poll_interval=POLL_INTERVAL, force_resubmit=False):
    # Serialize the entire read/modify/submit state transition across processes.
    # This is a local file mutex, never a database lock. No historical state is reset.
    from src.file_state import file_lock
    with file_lock(Path(state_path) if state_path else DEFAULT_STATE):
        return _convert_docx_locked(docx_path,output_pdf,cfg=cfg,env_path=env_path,state_path=state_path,
            cos_client=cos_client,api_fn=api_fn,token_fn=token_fn,fetch_fn=fetch_fn,
            poll_interval=poll_interval,force_resubmit=force_resubmit)


if __name__ == "__main__":
    main()
