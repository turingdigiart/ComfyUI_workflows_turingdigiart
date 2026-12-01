"""tt-tripo：机构自研 Tripo API 调用节点（3D 生成 / 后处理 / 绑骨 / 动画）。

十二个节点：
- TTTripoSubmit：POST /generation/text-to-model 提交生成任务（enable_api 默认关，防误扣费）。
- TTTripoImageTo3D：IMAGE → 上传 /files → POST /generation/image-to-model（input=file_token）。
- TTTripoMultiviewTo3D：2–4 张视图（连接顺序=front/left/back/right）→ 逐张上传 → POST /generation/multiview-to-model（inputs 用 view-key 格式）。
- TTTripoRigCheck：POST /animations/rig-check（免费）→ 轮询到结果，输出可绑性与推荐 rig_type，输入源原样透传。
- TTTripoRig：POST /animations/rig（约 25 credits）→ 自动绑骨，spec 默认 mixamo（可 tripo/actorcore/unity/unreal/vrm）。
- TTTripoAnimate：POST /animations/retarget（约 10 credits/条，最多 5 条）→ 预设动作应用到绑骨模型，默认原地播放。
- TTTripoFetch：GET /tasks/{task_id} 轮询取回，下载 GLB 与渲染预览图，不自动重试提交（防重复计费）。
  - OUTPUT_NODE=True：图以它收尾，输出（task_id/路径/状态）进入 /history 可取证；
  - 每次执行把 {task_id, status, model_path, preview_path, error, ts} 写入 output/Tripo/<task_id>.meta.json。
- TTTripoConvert / TTTripoRetopo / TTTripoSmartUV / TTTripoSegment / TTTripoMeshComplete：后处理阶段开关节点
  （enable_api=false 时透传跳过、不报错、不联网），产物 task_id 继续交给 Fetch 取回。

生成节点扩展参数（P2 / H3.1 共用，按非默认值才写进请求体）：quad、texture_quality、delight、auto_size、texture_seed。
模型下拉：v3.1-20260211（默认）/ v3.0-20250812 / v2.5-20250123 / P2-20260801（原生四边面，100–130 credits）。

配置：插件目录 tripo.local.json，可指向同区域的有序密钥池。TRIPO_API_KEY 显式指定单枚。
付费调用属 P1：真实生成前确认预算，enable_api 默认关闭。
"""

import io
import json
import os
import re
import struct
import tempfile
import time
import zipfile

import requests

# ComfyUI python_embeded 自带（见 requirements.txt 说明）
import comfy.model_management
import folder_paths
import numpy as np
import torch
from PIL import Image

from .key_pool import CreditRefused, completion_notice, load_settings, route_request, task_was_billed

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_OPTIONS = ["v3.1-20260211", "v3.0-20250812", "v2.5-20250123", "P2-20260801"]
# P2 = 原生四边面（tri ≤50k / quad ≤25k），面向绑定与实时管线；默认仍停在 H3.1，避免手滑跑贵 5 倍的档
MODEL_P2 = "P2-20260801"
TEXTURE_QUALITY = ["standard", "detailed", "extreme", "fast"]


def _gen_extra(payload, quad, texture_quality, delight, auto_size, texture_seed):
    """生成节点的扩展参数：只在非默认值时写进请求体，避免给 H 系列塞无关键。
    - quad：H3.1 输出四边面 FBX（需 face_limit）；P2 输出四边面网格。
    - texture_quality：standard / detailed / extreme(8K) / fast（fast 仅贴图 v3.5 可用）。
    - delight：贴图前去参考图光照；auto_size：按真实世界尺寸（米）缩放。
    - texture_seed：0=不传，只换贴图不换几何。"""
    if quad:
        payload["quad"] = True
    tq = str(texture_quality or "standard")
    if tq != "standard":
        payload["texture_quality"] = tq
    if delight:
        payload["delight"] = True
    if auto_size:
        payload["auto_size"] = True
    if int(texture_seed or 0) > 0:
        payload["texture_seed"] = int(texture_seed)
    return payload


def _load_config():
    return load_settings(PLUGIN_DIR)


def _no_key_msg():
    return (
        "未找到 API Key：请在本机插件目录 tt-tripo/tripo.local.json 填 api_key，"
        "或配置 key_pool_file，也可通过 TRIPO_API_KEY 显式指定。"
    )


def _source(value):
    """输入源三选一校验：生成任务 UUID / file_* token / http(s):// URL。
    返回 (normalized, kind)；不合法或为空返回 (None, None)。kind ∈ task_id|file_token|url。"""
    s = (value or "").strip()
    if not s:
        return None, None
    if re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", s):
        return s, "task_id"
    if re.match(r"^file_[A-Za-z0-9_-]+$", s):
        return s, "file_token"
    if re.match(r"^https?://\S+$", s):
        return s, "url"
    return None, None


def _glb_part_names(path):
    """GLB 最小解析：读取 JSON chunk，收集 tripo_part_* 节点名（meshes/nodes）。失败或不存在返回 []。"""
    try:
        with open(path, "rb") as f:
            magic, _, _ = struct.unpack("<4sII", f.read(12))
            if magic != b"glTF":
                return []
            while True:
                header = f.read(8)
                if len(header) < 8:
                    break
                clen, ctype = struct.unpack("<II", header)
                if ctype == 0x4E4F534A:  # 'JSON'
                    data = json.loads(f.read(clen).decode("utf-8", "replace"))
                    names = []
                    for m in data.get("meshes", []):
                        n = (m.get("name") or "")
                        if n.startswith("tripo_part_"):
                            names.append(n)
                    if not names:
                        for nd in data.get("nodes", []):
                            n = (nd.get("name") or "")
                            if n.startswith("tripo_part_"):
                                names.append(n)
                    return sorted(set(names))
                f.seek(clen, 1)
    except Exception:
        pass
    return []


def _tripo_outdir():
    out = os.path.join(folder_paths.get_output_directory(), "Tripo")
    os.makedirs(out, exist_ok=True)
    return out


def _now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_filename_part(s):
    """清洗文件名字段：替换 Windows 非法字符（含 ASCII 冒号，防 NTFS 备用流/误建文件）。"""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "")


def _write_meta(task_id, status, model_path, preview_path, error, ext="", retries=0, recovered=False, extra=None):
    """取证持久化：output/Tripo/<task_id>.meta.json（无任务 ID 时用时间戳文件名）。
    ext=模型文件扩展名（如 .fbx）；retries=实际重试次数；recovered=是否经重试/续传恢复；
    extra=附加字段字典（如 archive/files/unzip_dir/format_override），format_override 优先于 ext 推导。"""
    try:
        name = (_safe_filename_part(task_id) or ("no-task-" + _now_ts().replace(":", "").replace(" ", "-"))) + ".meta.json"
        data = {
            "task_id": task_id,
            "status": status,
            "model_path": model_path,
            "preview_path": preview_path,
            "error": error,
            "retries": int(retries or 0),
            "recovered": bool(recovered),
            "ts": _now_ts(),
        }
        extra = extra or {}
        if ext:
            data["ext"] = ext
            data["format"] = extra.get("format_override") or ext.lstrip(".").upper()
        for k, v in extra.items():
            if k != "format_override":
                data[k] = v
        with open(os.path.join(_tripo_outdir(), name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass  # 取证写入失败不影响主流程


def _send_json(cfg, method, path, payload=None):
    url = cfg["base_url"].rstrip("/") + path
    key = (cfg.get("api_key") or "").strip()
    if key.startswith("tcli_"):
        # 2026-11-27 实测：控制台列表里显示的是 client_id（tcli_…），Bearer 要传只显示一次的 secret（tsk_…）；
        # 用 client_id 调 .com 会返回 401 {"message":"Invalid API key","suggestion":"API key must start with 'tsk_'…"}。
        raise RuntimeError(
            "API Key 形态不对：tcli_ 前缀是 client_id，不是 API Secret；请在 Tripo 控制台重建/轮换密钥，"
            "把只显示一次的 tsk_ 开头的 secret 填进 tripo.local.json 的 api_key。"
        )
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    timeout = int(cfg.get("request_timeout") or 60)
    if method == "POST":
        r = requests.post(url, json=payload, headers=headers, timeout=timeout, allow_redirects=False)
    else:
        r = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
    if 300 <= r.status_code < 400:
        raise RuntimeError("Tripo 返回重定向，已停止本次请求。")
    if r.status_code >= 400:
        # Tripo 的错误体里带 code / message / suggestion（如「API key must start with 'tsk_'」），
        # raise_for_status 会把它丢掉，这里显式拼进异常文本，用户才看得懂 401。
        detail = ""
        body = None
        try:
            body = r.json()
            if isinstance(body, dict):
                detail = " code={0} message={1}".format(body.get("code"), body.get("message") or body.get("msg") or "")
                if body.get("suggestion"):
                    detail += " suggestion={0}".format(body.get("suggestion"))
        except Exception:
            detail = " body=" + (r.text or "")[:200]
        if (method == "POST" and r.status_code == 403 and isinstance(body, dict)
                and body.get("code") == 2010 and not body.get("data") and not body.get("task_id")):
            raise CreditRefused()
        raise RuntimeError("HTTP {0}{1}".format(r.status_code, detail))
    return r.json()


def _request_json(cfg, method, path, payload=None, *, images=None, model_path=None):
    # Bind remote task/file inputs to their creator. Local inputs can be uploaded
    # afresh after a definitive credit refusal, using the next account's own tokens.
    payload = payload or {}
    references = []
    if method == "GET" and path.startswith("/tasks/"):
        references.append(path[len("/tasks/"):])
    for field in ("input", "ref_image"):
        source, kind = _source(payload.get(field))
        if kind in ("file_token", "task_id"):
            references.append(source)

    def send(key):
        account = dict(cfg, api_key=key)
        request_body = dict(payload)
        local_token = None
        if model_path:
            local_token = _upload_model(account, model_path)
            request_body["input"] = local_token
        if images is not None:
            if path == "/generation/image-to-model":
                request_body["input"] = _upload_image(account, images[0])
            else:
                request_body["inputs"] = [
                    {view: _upload_image(account, image)}
                    for view, image in zip(TTTripoMultiviewTo3D.VIEW_KEYS, images)
                ]
        data = _send_json(account, method, path, request_body)
        resources = []
        if isinstance(data, dict) and data.get("code") == 0:
            if method == "POST":
                task_id = (data.get("data") or {}).get("task_id")
                if isinstance(task_id, str) and task_id.strip():
                    resources.append(task_id.strip())
                    if local_token:
                        resources.append(local_token)
                        cfg["last_upload"] = local_token
            else:
                resources.extend(references)
                if references:
                    cfg["observed_task_key"] = key
        return data, resources

    state_file = os.path.join(_tripo_outdir(), ".account-routing.sqlite3")
    return route_request(cfg, state_file, references, send, is_submission=method == "POST")


NET_RETRIES = 3
BACKOFF_SECONDS = [2, 4, 8]


def _check_interrupted():
    comfy.model_management.throw_exception_if_processing_interrupted()


def _sleep_interruptible(seconds):
    end = time.time() + seconds
    while time.time() < end:
        _check_interrupted()
        time.sleep(min(1.0, end - time.time()))


def _is_network_error(e):
    """仅网络类异常可重试（连接错误/超时/代理故障/流中断）；HTTP 状态错误与业务错误不重试。"""
    return isinstance(e, (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    ))


def _request_json_retry(cfg, method, path, payload=None, max_retries=NET_RETRIES):
    """查询任务状态（GET）带网络类有界重试：最多 max_retries 次、指数退避 2/4/8 秒、期间可中断。
    业务错误（code!=0）不抛异常、不重试，由调用方处理。返回 (data, attempts)。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            return _request_json(cfg, method, path, payload), attempts
        except requests.exceptions.RequestException as e:
            if not _is_network_error(e) or attempts > max_retries:
                raise
            _sleep_interruptible(BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)])


def _download_bytes_resumable(url, dest_path, timeout, max_retries=NET_RETRIES):
    """有界下载 + HTTP Range 断点续传：网络中断后从 .part 已下载字节续传；校验最终大小与
    Content-Length 一致（不一致视为失败并重试）。返回 (retries, recovered)。"""
    tmp = dest_path + ".part"
    retries = 0
    recovered = False
    for attempt in range(1, max_retries + 1):
        existing = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        headers = {"Range": "bytes={0}-".format(existing)} if existing > 0 else {}
        try:
            with requests.get(url, headers=headers, stream=True, timeout=timeout) as r:
                r.raise_for_status()
                if existing > 0 and r.status_code == 206:
                    total = existing + int(r.headers.get("Content-Length") or 0)
                    mode = "ab"
                    recovered = True
                else:
                    total = int(r.headers.get("Content-Length") or 0)
                    mode = "wb"
                    existing = 0
                with open(tmp, mode) as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            size = os.path.getsize(tmp)
            if total and size != total:
                raise RuntimeError("下载不完整：已收 {0}/{1} 字节".format(size, total))
            if not total and size <= 0:
                raise RuntimeError("下载为空文件且无 Content-Length。")
            os.replace(tmp, dest_path)
            return retries, recovered
        except requests.exceptions.RequestException as e:
            retries += 1
            if attempt >= max_retries or not _is_network_error(e):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            _sleep_interruptible(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])
        except RuntimeError:
            # 大小校验不一致：已有部分字节视为断点，继续重试
            retries += 1
            if attempt >= max_retries:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            _sleep_interruptible(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])
    raise RuntimeError("下载失败（已重试 {0} 次）".format(max_retries))


def _blank_image():
    return torch.zeros((1, 1, 1, 3), dtype=torch.float32)


def _download_image(cfg, url, task_id):
    png = os.path.join(_tripo_outdir(), task_id + "_preview.png")
    tmp = png + ".dl"
    retries, recovered = _download_bytes_resumable(url, tmp, int(cfg.get("request_timeout") or 120))
    img = Image.open(tmp).convert("RGB")
    img.save(png)
    try:
        os.unlink(tmp)
    except OSError:
        pass
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr)[None, ...], png, retries, recovered


_MODEL_EXTS = [".fbx", ".obj", ".glb", ".gltf", ".stl", ".3mf", ".usdz"]


def _model_ext(url):
    """从 model_url 的 URL 后缀推断扩展名（忽略查询串）；返回 (ext, known)。
    known=False 表示后缀不在已知列表（回退 .glb，下载后需嗅探文件头，可能是 zip）。"""
    path = (url or "").split("?")[0].strip().lower()
    for ext in _MODEL_EXTS:
        if path.endswith(ext):
            return ext, True
    return ".glb", False


def _download_model(cfg, url, task_id):
    ext, _ = _model_ext(url)
    local = os.path.join(_tripo_outdir(), task_id + ext)
    retries, recovered = _download_bytes_resumable(url, local, max(int(cfg.get("request_timeout") or 60), 120))
    return local, ext, retries, recovered


def _check_upload_response(response):
    if 300 <= response.status_code < 400:
        raise RuntimeError("Tripo 上传返回重定向，已停止发送文件。")
    response.raise_for_status()


def _upload_image(cfg, tensor):
    """IMAGE tensor → 临时 PNG → multipart POST {base}/files → file_token；上传后清理临时文件。
    兼容 3D (H,W,C) 与 4D (B,H,W,C) 输入（Multiview batch 拆分后的切片为 3D）。"""
    if tensor.ndim == 4:
        tensor = tensor[0]
    arr = (tensor.clamp(0, 1).cpu().numpy() * 255.0 + 0.5).astype(np.uint8)
    img = Image.fromarray(arr, "RGB")
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    try:
        tmp.close()
        img.save(tmp.name, format="PNG")
        with open(tmp.name, "rb") as f:
            r = requests.post(
                cfg["base_url"].rstrip("/") + "/files",
                files={"file": ("upload.png", f, "image/png")},
                headers={"Authorization": "Bearer " + cfg["api_key"]},
                allow_redirects=False,
                timeout=int(cfg.get("request_timeout") or 120),
            )
        _check_upload_response(r)
        data = r.json()
        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else None
            msg = (data.get("message") or data.get("msg") or "") if isinstance(data, dict) else ""
            raise RuntimeError("上传失败：code={0} msg={1}".format(code, msg))
        token = ((data.get("data") or {}).get("file_token") or "").strip()
        if not token:
            raise RuntimeError("上传失败：响应缺少 file_token。")
        return token
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def _upload_model(cfg, path):
    """本地模型文件 → multipart POST {base}/files → file_token。
    绑骨 / 重定向等接口的 input 只接受 task_id / file_token / URL，本地 GLB 必须先上传。
    限制：GLB / FBX / OBJ / STL，单文件 ≤150 MB（平台硬限制）。"""
    p = os.path.abspath(str(path).strip().strip('"'))
    if not os.path.isfile(p):
        raise RuntimeError("模型文件不存在：{0}".format(p))
    size = os.path.getsize(p)
    if size > 150 * 1024 * 1024:
        raise RuntimeError("模型文件 {0:.1f} MB 超过平台 150 MB 上限，请先减面或改用 task_id。".format(size / 1048576.0))
    ext = os.path.splitext(p)[1].lower()
    if ext not in (".glb", ".fbx", ".obj", ".stl"):
        raise RuntimeError("模型格式 {0} 不受支持：仅 GLB / FBX / OBJ / STL。".format(ext or "未知"))
    with open(p, "rb") as f:
        r = requests.post(
            cfg["base_url"].rstrip("/") + "/files",
            files={"file": (os.path.basename(p), f, "application/octet-stream")},
            headers={"Authorization": "Bearer " + cfg["api_key"]},
            allow_redirects=False,
            timeout=max(int(cfg.get("request_timeout") or 120), 180),
        )
    _check_upload_response(r)
    data = r.json()
    if not isinstance(data, dict) or data.get("code") != 0:
        code = data.get("code") if isinstance(data, dict) else None
        msg = (data.get("message") or data.get("msg") or "") if isinstance(data, dict) else ""
        raise RuntimeError("模型上传失败：code={0} msg={1}".format(code, msg))
    token = ((data.get("data") or {}).get("file_token") or "").strip()
    if not token:
        raise RuntimeError("模型上传失败：响应缺少 file_token。")
    return token


def _resolve_input(task_id, model_path):
    """输入源解析：优先本地模型路径（上传 /files），否则解析 task_id/file_token/URL。
    返回 (src, kind, note)；不合法抛 RuntimeError。"""
    local = (model_path or "").strip().strip('"')
    if local:
        return "", "local", "本地模型 {0} 已上传".format(os.path.basename(local))
    src, kind = _source(task_id)
    if not src:
        raise RuntimeError("输入源无效或为空：支持生成任务 UUID / file_token / http(s) URL，或在 model_path 填本地模型路径。")
    return src, kind, ""


class TTTripoSubmit:
    """提交文生 3D 任务；enable_api=false 时不发任何网络请求。
    失败时把「ERROR:<原因>」写入 task_id 输出（供 Fetch 透传取证），调用信息保留完整原因。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "enable_api": ("BOOLEAN", {"default": False}),
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "model": (MODEL_OPTIONS, {"default": "v3.1-20260211"}),
                "negative_prompt": ("STRING", {"default": "", "multiline": True}),
                "face_limit": ("INT", {"default": 100000, "min": -1, "max": 1000000}),
                "texture": ("BOOLEAN", {"default": True}),
                "pbr": ("BOOLEAN", {"default": True}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF}),
                "quad": ("BOOLEAN", {"default": False, "tooltip": "四边面输出：H3.1 出 FBX 四边面（建议同时给 face_limit）；P2 出四边面网格（上限 25k quad）"}),
                "texture_quality": (TEXTURE_QUALITY, {"default": "standard", "tooltip": "standard/detailed/extreme(8K)/fast；fast 仅贴图 v3.5 可用。选 detailed/extreme 会加收积分"}),
                "delight": ("BOOLEAN", {"default": False, "tooltip": "贴图前去参考图光照；参考图有强光时建议开"}),
                "auto_size": ("BOOLEAN", {"default": False, "tooltip": "按真实世界尺寸（米）缩放模型"}),
                "texture_seed": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF, "tooltip": "0=不传；固定几何、只换贴图时用"}),
            }
        }

    def run(self, enable_api, prompt, model, negative_prompt, face_limit, texture, pbr, seed,
            quad=False, texture_quality="standard", delight=False, auto_size=False, texture_seed=0):
        if not enable_api:
            return ("ERROR:enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。",
                    "enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。")
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        if not prompt or not prompt.strip():
            return ("ERROR:prompt 为空：文生 3D 需要 prompt（≤1024 字符）。",
                    "prompt 为空：文生 3D 需要 prompt（≤1024 字符）。")
        payload = {
            "prompt": prompt.strip(),
            "model": model,
            "texture": bool(texture),
            "pbr": bool(pbr),
            "face_limit": int(face_limit),
        }
        if negative_prompt and negative_prompt.strip():
            payload["negative_prompt"] = negative_prompt.strip()
        if int(seed) != 0:
            payload["model_seed"] = int(seed)
        _gen_extra(payload, quad, texture_quality, delight, auto_size, texture_seed)
        try:
            data = _request_json(cfg, "POST", "/generation/text-to-model", payload)
        except Exception as e:
            return ("ERROR:提交失败（网络/配置）：{0}".format(e), "提交失败（网络/配置）：{0}".format(e))
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        task_id = ((data.get("data") or {}).get("task_id") or "").strip()
        if not task_id:
            return ("ERROR:提交失败：响应缺少 task_id。", "提交失败：响应缺少 task_id。")
        info = "已提交：task_id={0}；model={1}；texture={2}；pbr={3}；face_limit={4}；seed={5}（0=不传 model_seed）；quad={6}；texture_quality={7}；delight={8}；auto_size={9}；texture_seed={10}".format(
            task_id, model, bool(texture), bool(pbr), int(face_limit), int(seed),
            bool(quad), texture_quality, bool(delight), bool(auto_size), int(texture_seed)
        )
        return (task_id, info)


class TTTripoFetch:
    """轮询任务并取回结果；OUTPUT_NODE=True（输出进入 /history 可取证），
    每次执行写 output/Tripo/<task_id>.meta.json 取证（含 retries/recovered）；
    查询与下载对网络类异常做有界重试（2/4/8s 退避）+ HTTP Range 断点续传，**绝不重试提交**。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "IMAGE", "STRING")
    RETURN_NAMES = ("模型路径", "预览图", "状态")
    FUNCTION = "run"
    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "forceInput": True}),
                "wait_seconds": ("INT", {"default": 600, "min": 1, "max": 86400}),
                "poll_interval": ("INT", {"default": 5, "min": 1, "max": 300}),
                "refresh_id": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF}),
            }
        }

    def run(self, task_id, wait_seconds, poll_interval, refresh_id):
        blank = _blank_image()
        task_id = (task_id or "").strip()
        notice = ""

        def finish(path, image, status, error, retries=0, recovered=False):
            status += notice
            _write_meta(task_id or "", status, path or "", "", error, "", retries, recovered)
            return {"ui": {"text": [status]}, "result": (path, image, status)}

        if task_id.startswith("ERROR:"):
            status = task_id
            return finish("", blank, status, status)
        if not task_id:
            status = "task_id 为空：请先连线 TTTripoSubmit 的 task_id 输出，或手工粘贴任务 ID。"
            return finish("", blank, status, status)
        cfg = _load_config()
        if not cfg["api_key"]:
            status = _no_key_msg()
            return finish("", blank, status, status)
        interval = max(1, int(cfg.get("poll_interval") or poll_interval or 5))
        deadline = time.time() + int(wait_seconds)
        status = "unknown"
        total_retries = 0
        recovered = False
        while time.time() < deadline:
            try:
                data, attempts = _request_json_retry(cfg, "GET", "/tasks/" + task_id)
                if attempts > 1:
                    total_retries += attempts - 1
                    recovered = True
            except Exception as e:
                status = "查询失败（网络/配置，已重试 {0} 次）：{1}".format(total_retries, e)
                return finish("", blank, status, status, total_retries, recovered)
            if not isinstance(data, dict) or data.get("code") != 0:
                code = (data or {}).get("code") if isinstance(data, dict) else None
                status = "查询失败：code={0}".format(code)
                return finish("", blank, status, status, total_retries, recovered)
            d = data.get("data") or {}
            status = d.get("status") or "unknown"
            if status == "success":
                break
            if status in ("failed", "cancelled", "banned", "expired"):
                status = "任务终态 {0}：error_code={1} error_message={2}".format(
                    status, d.get("error_code"), d.get("error_message", "")
                )
                return finish("", blank, status, status, total_retries, recovered)
            # queued / running / unknown：继续轮询，不重复提交
            _sleep_interruptible(interval)
        else:
            status = "等待超时（{0}s）：任务仍为 {1}。可用同一 task_id 再次取回，无需重新提交。".format(int(wait_seconds), status)
            return finish("", blank, status, status, total_retries, recovered)
        if task_was_billed(d):
            deadline_balance = time.monotonic() + 25

            def fetch_balance(key):
                remaining = int(deadline_balance - time.monotonic())
                if remaining < 1:
                    raise TimeoutError("Tripo 余额检查超时")
                account = dict(cfg, api_key=key, request_timeout=min(remaining, 4))
                return _send_json(account, "GET", "/account/balance")

            state_file = os.path.join(_tripo_outdir(), ".account-routing.sqlite3")
            notice = completion_notice(PLUGIN_DIR, state_file, cfg, task_id, fetch_balance)
        out = d.get("output") or {}
        model_url = out.get("model_url") or ""
        image_url = out.get("rendered_image_url") or ""
        local_path = ""
        ext = ""
        meta_extra = {}
        try:
            if model_url:
                local_path, ext, dl_retries, dl_recovered = _download_model(cfg, model_url, task_id)
                total_retries += dl_retries
                recovered = recovered or dl_recovered
        except Exception as e:
            status = "模型下载失败（含 {0} 次下载重试）：{1}".format(total_retries, e)
            return finish("", blank, status, status, total_retries, recovered)
        # URL 后缀不在已知列表时嗅探文件头：PK → zip（OBJ 等转换常以 zip 交付 obj+mtl+贴图）
        _, ext_known = _model_ext(model_url)
        fmt_hint = ""
        di = d.get("input")
        if isinstance(di, dict):
            fmt_hint = str(di.get("format") or "").upper()
        if not ext_known and local_path and os.path.isfile(local_path):
            try:
                with open(local_path, "rb") as fh:
                    magic = fh.read(4)
            except OSError:
                magic = b""
            if magic == b"PK\x03\x04":
                zip_path = os.path.join(_tripo_outdir(), task_id + ".zip")
                if os.path.abspath(zip_path) != os.path.abspath(local_path):
                    if os.path.exists(zip_path):
                        os.unlink(zip_path)
                    os.replace(local_path, zip_path)
                local_path = zip_path
                ext = ".zip"
                label = fmt_hint or "ZIP"
                unzip_dir = os.path.join(_tripo_outdir(), _safe_filename_part(task_id) + "_" + label)
                os.makedirs(unzip_dir, exist_ok=True)
                files = []
                try:
                    with zipfile.ZipFile(zip_path) as zf:
                        zf.extractall(unzip_dir)
                        files = sorted(zf.namelist())
                except Exception as e:
                    status = "success（zip 已下载 {0}）；解包失败：{1}".format(local_path, e) + notice
                    _write_meta(task_id, status, local_path, "", "", ext, total_retries, recovered,
                                {"archive": True, "unzip_dir": unzip_dir, "files": files, "format_override": fmt_hint or "ZIP"})
                    return {"ui": {"text": [status]}, "result": (local_path, blank, status)}
                meta_extra = {"archive": True, "unzip_dir": unzip_dir, "files": files, "format_override": fmt_hint or "ZIP"}
        parts_note = ""
        if ext == ".glb" and local_path and os.path.isfile(local_path):
            parts = _glb_part_names(local_path)
            if parts:
                meta_extra["parts"] = parts
                parts_note = "；分件节点 {0} 个（{1}）".format(len(parts), ",".join(parts))
        image = blank
        preview_path = ""
        try:
            if image_url:
                image, preview_path, dl_retries, dl_recovered = _download_image(cfg, image_url, task_id)
                total_retries += dl_retries
                recovered = recovered or dl_recovered
        except Exception as e:
            status = "success（模型已下载{0}）；预览图下载失败：{1}".format(ext, e) + notice
            _write_meta(task_id, status, local_path, "", str(e), ext, total_retries, recovered, meta_extra)
            return {"ui": {"text": [status]}, "result": (local_path, blank, status)}
        unpack_note = ""
        if meta_extra.get("archive"):
            unpack_note = "（解包 {0} 个文件至 {1}）".format(len(meta_extra.get("files") or []), meta_extra.get("unzip_dir"))
        status = "success：模型 {0}{1}；预览图 {2}；credits_consumed={3}{4}".format(
            local_path or model_url, unpack_note, preview_path or ("已下载" if image_url else "未提供"), d.get("credits_consumed"), parts_note
        )
        status += notice
        _write_meta(task_id, status, local_path, preview_path, "", ext, total_retries, recovered, meta_extra)
        return {"ui": {"text": [status]}, "result": (local_path, image, status)}


class TTTripoImageTo3D:
    """图生 3D：IMAGE → 上传 /files → POST /generation/image-to-model（input=file_token）。
    enable_api=false 不发任何请求；失败把 ERROR:<原因> 写入 task_id 输出。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "model": (MODEL_OPTIONS, {"default": "v3.1-20260211"}),
                "face_limit": ("INT", {"default": 100000, "min": -1, "max": 1000000}),
                "texture": ("BOOLEAN", {"default": True}),
                "pbr": ("BOOLEAN", {"default": True}),
                "texture_alignment": (["original_image", "geometry"], {"default": "original_image"}),
                "orientation": (["default", "align_image"], {"default": "default"}),
                "enable_image_autofix": ("BOOLEAN", {"default": False}),
                "quad": ("BOOLEAN", {"default": False, "tooltip": "四边面输出：H3.1 出 FBX 四边面；P2 出四边面网格（上限 25k quad）"}),
                "texture_quality": (TEXTURE_QUALITY, {"default": "standard", "tooltip": "standard/detailed/extreme(8K)/fast；选 detailed/extreme 会加收积分"}),
                "delight": ("BOOLEAN", {"default": False, "tooltip": "贴图前去参考图光照；照片类参考图建议开"}),
                "auto_size": ("BOOLEAN", {"default": False, "tooltip": "按真实世界尺寸（米）缩放模型"}),
                "texture_seed": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF, "tooltip": "0=不传；只换贴图不换几何"}),
            }
        }

    def run(self, image, enable_api, model, face_limit, texture, pbr, texture_alignment, orientation, enable_image_autofix,
            quad=False, texture_quality="standard", delight=False, auto_size=False, texture_seed=0):
        if not enable_api:
            return ("ERROR:enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。",
                    "enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。")
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        payload = {
            "model": model,
            "texture": bool(texture),
            "pbr": bool(pbr),
            "face_limit": int(face_limit),
            "texture_alignment": texture_alignment,
            "orientation": orientation,
            "enable_image_autofix": bool(enable_image_autofix),
        }
        _gen_extra(payload, quad, texture_quality, delight, auto_size, texture_seed)
        try:
            data = _request_json(cfg, "POST", "/generation/image-to-model", payload, images=[image])
        except Exception as e:
            err = "提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        task_id = ((data.get("data") or {}).get("task_id") or "").strip()
        if not task_id:
            return ("ERROR:提交失败：响应缺少 task_id。", "提交失败：响应缺少 task_id。")
        info = "已提交：task_id={0}；model={1}；texture={2}；pbr={3}；face_limit={4}；texture_alignment={5}；orientation={6}；autofix={7}；quad={8}；texture_quality={9}；delight={10}；auto_size={11}；texture_seed={12}".format(
            task_id, model, bool(texture), bool(pbr), int(face_limit), texture_alignment, orientation, bool(enable_image_autofix),
            bool(quad), texture_quality, bool(delight), bool(auto_size), int(texture_seed)
        )
        return (task_id, info)


class TTTripoMultiviewTo3D:
    """多视图生 3D：images 单 IMAGE 输入承载图像批次（2–4 张，batch 顺序 = front/left/back/right，第一张视为 front）
    → 逐张上传 /files → POST /generation/multiview-to-model（inputs 为 view-key 格式）。
    多图用 ComfyUI 自带 ImageBatch 串联成单链输入（4 张 = 3 个 ImageBatch）。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    VIEW_KEYS = ["front", "left", "back", "right"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE", {}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "model": (MODEL_OPTIONS, {"default": "v3.1-20260211"}),
                "face_limit": ("INT", {"default": 100000, "min": -1, "max": 1000000}),
                "texture": ("BOOLEAN", {"default": True}),
                "pbr": ("BOOLEAN", {"default": True}),
                "orientation": (["default", "align_image"], {"default": "default"}),
                "quad": ("BOOLEAN", {"default": False, "tooltip": "四边面输出：H3.1 出 FBX 四边面；P2 出四边面网格（上限 25k quad）"}),
                "texture_quality": (TEXTURE_QUALITY, {"default": "standard", "tooltip": "standard/detailed/extreme(8K)/fast；选 detailed/extreme 会加收积分"}),
                "delight": ("BOOLEAN", {"default": False, "tooltip": "贴图前去参考图光照"}),
                "auto_size": ("BOOLEAN", {"default": False, "tooltip": "按真实世界尺寸（米）缩放模型"}),
                "texture_seed": ("INT", {"default": 0, "min": 0, "max": 0x7FFFFFFF, "tooltip": "0=不传；只换贴图不换几何"}),
            }
        }

    def run(self, images, enable_api, model, face_limit, texture, pbr, orientation,
            quad=False, texture_quality="standard", delight=False, auto_size=False, texture_seed=0):
        # 单 IMAGE 输入承载批次：batch 张量 (B,H,W,C) 按 batch 维拆分；3D 单张包装成列表。
        if not isinstance(images, (list, tuple)):
            images = [images] if images.ndim == 3 else [images[i] for i in range(images.shape[0])]
        count = len(images)
        if not enable_api:
            return ("ERROR:enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。",
                    "enable_api 未开启：未发起任何网络请求。确认参数与预算后打开 enable_api。")
        if count < 2 or count > 4:
            err = "视图数量 {0} 张：需要 2–4 张（batch 顺序=front/left/back/right，第一张视为 front，front 必填；多图请用 ImageBatch 串联成单链输入）。".format(count)
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        payload = {
            "model": model,
            "texture": bool(texture),
            "pbr": bool(pbr),
            "face_limit": int(face_limit),
            "orientation": orientation,
        }
        _gen_extra(payload, quad, texture_quality, delight, auto_size, texture_seed)
        try:
            data = _request_json(cfg, "POST", "/generation/multiview-to-model", payload, images=images)
        except Exception as e:
            err = "提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        task_id = ((data.get("data") or {}).get("task_id") or "").strip()
        if not task_id:
            return ("ERROR:提交失败：响应缺少 task_id。", "提交失败：响应缺少 task_id。")
        info = "已提交：task_id={0}；views={1}；model={2}；texture={3}；pbr={4}；face_limit={5}；orientation={6}；quad={7}；texture_quality={8}；delight={9}；auto_size={10}；texture_seed={11}".format(
            task_id, ",".join(self.VIEW_KEYS[:count]), model, bool(texture), bool(pbr), int(face_limit), orientation,
            bool(quad), texture_quality, bool(delight), bool(auto_size), int(texture_seed)
        )
        return (task_id, info)


class TTTripoConvert:
    """格式转换：POST /models/convert 把已有生成任务转为 FBX/OBJ/GLTF/USDZ/STL/3MF（异步，返回新 task_id）。
    quad=true 会强制输出 FBX；OBJ 无动画、STL/3MF 仅几何。转换任务用 TTTripoFetch 轮询取回。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    FORMAT_OPTIONS = ["FBX", "OBJ", "GLTF", "USDZ", "STL", "3MF"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "粘贴已成功生成任务的 ID；也可在 UI 把本 widget 转输入槽，连线 Submit/ImageTo3D/MultiviewTo3D 的 task_id 输出"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "format": (cls.FORMAT_OPTIONS, {"default": "FBX"}),
                "quad": ("BOOLEAN", {"default": False}),
                "face_limit": ("INT", {"default": 0, "min": 0, "max": 10000000, "tooltip": "0=不传；quad=true 且未设置时平台默认 1 万面"}),
                "texture_size": ("INT", {"default": 4096, "min": 0, "max": 8192}),
            }
        }

    def run(self, task_id, enable_api, format, quad, face_limit, texture_size):
        src = (task_id or "").strip()
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            # 阶段开关语义：false = 本阶段跳过，不联网、原样透传 task_id、不报错
            return (task_id,
                    "已跳过（未启用）转换：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交转换任务（约 5 credits）。")
        src, _kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：支持生成任务 UUID / file_token / http(s) URL 三选一（分件任务 ID 需经 file_token 或 URL 桥接）。"
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        fmt = str(format or "FBX").upper()
        if fmt not in self.FORMAT_OPTIONS:
            err = "format 值无效：{0}（可选 {1}）。".format(format, "/".join(self.FORMAT_OPTIONS))
            return ("ERROR:" + err, err)
        quad = bool(quad)
        fl = int(face_limit or 0)
        ts = int(texture_size or 4096)
        payload = {"input": src, "format": fmt, "quad": quad, "texture_size": ts}
        if fl > 0:
            payload["face_limit"] = fl
        try:
            data = _request_json(cfg, "POST", "/models/convert", payload)
        except Exception as e:
            err = "转换提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "转换提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:转换提交失败：响应缺少 task_id。", "转换提交失败：响应缺少 task_id。")
        note = "；quad=true 将强制输出 FBX" if quad else ""
        info = "转换已提交：源任务={0}；convert_task_id={1}；format={2}；quad={3}；face_limit={4}（0=未传）；texture_size={5}{6}；预计约 5 credits".format(
            src, cid, fmt, quad, fl, ts, note
        )
        return (cid, info)


class TTTripoRetopo:
    """重拓扑（可带 UV）：POST /v3/mesh/decimate（异步，返回新 task_id）。
    enable_api=false 时本阶段跳过：不联网、原样透传 task_id、不报错。smart_uv 仅 v3.0 有效。
    成本口径：v3.0 约 35 credits、quad=true 约 40 credits（写进调用信息与模板说明卡）。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    RETOPO_MODELS = ["v3.0", "v2.0", "v1.0"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "粘贴已有任务的 ID，或从上一阶段（生成/重拓扑/SmartUV）的 task_id 连线"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "model": (cls.RETOPO_MODELS, {"default": "v3.0", "tooltip": "重拓扑模型版本；smart_uv 仅 v3.0 有效"}),
                "face_limit": ("INT", {"default": 10000, "min": 0, "max": 10000000, "tooltip": "0=不传（用平台默认）；重拓扑目标面数"}),
                "quad": ("BOOLEAN", {"default": False, "tooltip": "true=四边形重拓扑（约 40 credits，默认三角约 35 credits）"}),
                "smart_uv": ("BOOLEAN", {"default": False, "tooltip": "自动展开 UV（仅 v3.0 有效；v1.0/v2.0 与 true 组合会在客户端拦截）"}),
                "bake": ("BOOLEAN", {"default": True, "tooltip": "烘焙贴图；v1.0 不传此参数"}),
            }
        }

    def run(self, task_id, enable_api, model, face_limit, quad, smart_uv, bake):
        src = (task_id or "").strip()
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id,
                    "已跳过（未启用）重拓扑：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交重拓扑任务（v3.0 约 35 credits，quad=true 约 40 credits）。")
        src, _kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：支持生成任务 UUID / file_token / http(s) URL 三选一（分件任务 ID 需经 file_token 或 URL 桥接）。"
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        model = str(model or "v3.0")
        if model not in self.RETOPO_MODELS:
            err = "model 值无效：{0}（可选 {1}）。".format(model, "/".join(self.RETOPO_MODELS))
            return ("ERROR:" + err, err)
        quad = bool(quad)
        smart_uv = bool(smart_uv)
        if smart_uv and model in ("v1.0", "v2.0"):
            err = "smart_uv 仅 v3.0 有效：当前 model={0} 与 smart_uv=true 冲突，请改用 v3.0 或关闭 smart_uv（未发起请求）。".format(model)
            return ("ERROR:" + err, err)
        fl = int(face_limit or 0)
        payload = {"input": src, "model": model, "quad": quad}
        if fl > 0:
            payload["face_limit"] = fl
        if smart_uv:
            payload["smart_uv"] = True
        if model != "v1.0":
            payload["bake"] = bool(bake)
        try:
            data = _request_json(cfg, "POST", "/mesh/decimate", payload)
        except Exception as e:
            err = "重拓扑提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "重拓扑提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:重拓扑提交失败：响应缺少 task_id。", "重拓扑提交失败：响应缺少 task_id。")
        cost = "约 40 credits（quad）" if quad else "约 35 credits"
        info = "重拓扑已提交：源任务={0}；retopo_task_id={1}；model={2}；face_limit={3}（0=未传）；quad={4}；smart_uv={5}；bake={6}（v1.0 不传）；预计 {7}".format(
            src, cid, model, fl, quad, smart_uv, bool(bake), cost
        )
        return (cid, info)


class TTTripoSmartUV:
    """SmartUV：POST /v3/mesh/uv（异步，返回新 task_id）。
    enable_api=false 时本阶段跳过：不联网、原样透传 task_id、不报错。约 20 credits。
    平台限制：输入 ≤8 万等效三角面（超出需先重拓扑减面）。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    EXPORT_ORIENTATIONS = ["默认(不传)", "+x", "-x", "+y", "-y"]
    COMPRESS_OPTIONS = ["无", "geometry"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "粘贴已有任务的 ID，或从上一阶段节点连线；输入 ≤8 万等效三角面"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "bake": ("BOOLEAN", {"default": True}),
                "export_orientation": (cls.EXPORT_ORIENTATIONS, {"default": "默认(不传)", "tooltip": "默认不传；可选 +x/-x/+y/-y 导出朝向"}),
                "compress": (cls.COMPRESS_OPTIONS, {"default": "无", "tooltip": "geometry=几何压缩；默认不传"}),
            }
        }

    def run(self, task_id, enable_api, bake, export_orientation, compress):
        src = (task_id or "").strip()
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id,
                    "已跳过（未启用）SmartUV：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交 SmartUV 任务（约 20 credits）。")
        src, _kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：支持生成任务 UUID / file_token / http(s) URL 三选一（分件任务 ID 需经 file_token 或 URL 桥接）。"
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        exp = str(export_orientation or "")
        comp = str(compress or "")
        payload = {"input": src, "bake": bool(bake)}
        if exp and exp != "默认(不传)":
            payload["export_orientation"] = exp
        if comp == "geometry":
            payload["compress"] = comp
        try:
            data = _request_json(cfg, "POST", "/mesh/uv", payload)
        except Exception as e:
            err = "SmartUV 提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "SmartUV 提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:SmartUV 提交失败：响应缺少 task_id。", "SmartUV 提交失败：响应缺少 task_id。")
        info = "SmartUV 已提交：源任务={0}；smartuv_task_id={1}；bake={2}；export_orientation={3}（默认未传）；compress={4}；预计约 20 credits".format(
            src, cid, bool(bake), exp, comp
        )
        return (cid, info)


class TTTripoSegment:
    """平台分件（方案 A）：POST /v3/mesh/segment（异步，返回新 task_id）。约 40 credits/次。
    输出 GLB 节点名 = tripo_part_0/1/…（Fetch 会解析并写入 meta.parts）。
    enable_api=false 时本阶段跳过：不联网、原样透传 task_id、不报错。
    v2.0 为 Beta（语义分件）：granularity/split_by_connectivity/ref_image 仅 v2 有效，v1 时忽略并提示。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    SEGMENT_MODELS = ["v1.0-20250506", "v2.0-20260430"]
    GRANULARITIES = ["balanced", "simple", "detailed"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "输入源三选一：生成任务 UUID / file_token / http(s) URL（分件任务 ID 需经 file_token/URL 桥接才能继续下游优化）"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "model": (cls.SEGMENT_MODELS, {"default": "v1.0-20250506", "tooltip": "v1.0=几何分件（默认）；v2.0=Beta 语义分件"}),
                "granularity": (cls.GRANULARITIES, {"default": "balanced", "tooltip": "仅 v2.0 有效（simple/balanced/detailed）"}),
                "split_by_connectivity": ("BOOLEAN", {"default": True, "tooltip": "仅 v2.0 有效；按连通性拆分"}),
                "ref_image": ("STRING", {"default": "", "tooltip": "仅 v2.0 有效；file_token 或 URL，提供后忽略 granularity/split_by_connectivity"}),
            }
        }

    def run(self, task_id, enable_api, model, granularity, split_by_connectivity, ref_image):
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id,
                    "已跳过（未启用）分件：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交分件任务（约 40 credits/次）。")
        src, _kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：支持生成任务 UUID / file_token / http(s) URL 三选一。"
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        model = str(model or "v1.0-20250506")
        if model not in self.SEGMENT_MODELS:
            err = "model 值无效：{0}（可选 {1}）。".format(model, "/".join(self.SEGMENT_MODELS))
            return ("ERROR:" + err, err)
        granularity = str(granularity or "balanced")
        payload = {"input": src, "model": model}
        ignore_note = ""
        if model == "v2.0-20260430":
            ref = (ref_image or "").strip()
            if ref:
                payload["ref_image"] = ref
            else:
                payload["segmentation_granularity"] = granularity
                payload["split_by_connectivity"] = bool(split_by_connectivity)
        else:
            ignored = []
            if granularity != "balanced":
                ignored.append("granularity")
            if not split_by_connectivity:
                ignored.append("split_by_connectivity")
            if (ref_image or "").strip():
                ignored.append("ref_image")
            if ignored:
                ignore_note = "；v1 已忽略 v2 独有参数（{0}）".format(",".join(ignored))
        try:
            data = _request_json(cfg, "POST", "/mesh/segment", payload)
        except Exception as e:
            err = "分件提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "分件提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:分件提交失败：响应缺少 task_id。", "分件提交失败：响应缺少 task_id。")
        info = "分件已提交：源={0}；segment_task_id={1}；model={2}；granularity={3}；split_by_connectivity={4}；ref_image={5}；预计约 40 credits{6}".format(
            src, cid, model, granularity, bool(split_by_connectivity), (ref_image or "").strip() or "未提供", ignore_note
        )
        return (cid, info)


class TTTripoMeshComplete:
    """分件补洞：POST /v3/mesh/complete（异步）。input=分件/mesh 任务 ID（或 file_token/URL）。
    费用文档未标，以平台实际计费为准。enable_api=false 时透传跳过不报错。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    COMPLETION_MODES = ["ai_completion", "quick_cap"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "分件/mesh 任务 ID（或 file_token/URL）"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "part_names": ("STRING", {"default": "", "tooltip": "逗号分隔节点名（如 tripo_part_0,tripo_part_1）；空=全部"}),
                "completion_mode": (cls.COMPLETION_MODES, {"default": "ai_completion", "tooltip": "ai_completion=AI 补全（默认）；quick_cap=快速封盖"}),
            }
        }

    def run(self, task_id, enable_api, part_names, completion_mode):
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id,
                    "已跳过（未启用）补洞：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交补洞任务（费用以平台计费为准）。")
        src, _kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：支持分件任务 UUID / file_token / http(s) URL 三选一。"
            return ("ERROR:" + err, err)
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        mode = str(completion_mode or "ai_completion")
        if mode not in self.COMPLETION_MODES:
            err = "completion_mode 值无效：{0}（可选 {1}）。".format(completion_mode, "/".join(self.COMPLETION_MODES))
            return ("ERROR:" + err, err)
        parts = [p.strip() for p in (part_names or "").split(",") if p.strip()]
        payload = {"input": src, "model": "v1.0", "completion_mode": mode}
        if parts:
            payload["part_names"] = parts
        try:
            data = _request_json(cfg, "POST", "/mesh/complete", payload)
        except Exception as e:
            err = "补洞提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            if isinstance(data, dict):
                code = data.get("code")
                msg = data.get("message") or data.get("msg") or ""
            else:
                code, msg = None, ""
            err = "补洞提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:补洞提交失败：响应缺少 task_id。", "补洞提交失败：响应缺少 task_id。")
        info = "补洞已提交：源={0}；complete_task_id={1}；part_names={2}（空=全部）；completion_mode={3}；费用以平台计费为准".format(
            src, cid, ",".join(parts) if parts else "全部", mode
        )
        return (cid, info)


class TTTripoRigCheck:
    """绑骨前检查：POST /animations/rig-check（免费 0 credits，异步）。
    提交后轮询到结果，输出「输入源原样透传 + 可绑性/推荐 rig_type」——这样它能串在生成与绑骨之间而不改变数据流。
    enable_api=false 时原样透传 task_id、不联网。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "生成任务 UUID / file_token / 公网 URL；本地模型改用下面的 model_path"}),
                "enable_api": ("BOOLEAN", {"default": False, "tooltip": "本接口免费（0 credits）；开启后只做兼容性检查，不产生费用"}),
                "model_path": ("STRING", {"default": "", "tooltip": "本地模型路径（GLB/FBX/OBJ/STL，≤150MB）；填了优先于 task_id"}),
                "wait_seconds": ("INT", {"default": 120, "min": 10, "max": 1800}),
                "poll_interval": ("INT", {"default": 5, "min": 1, "max": 60}),
            }
        }

    def run(self, task_id, enable_api, model_path, wait_seconds, poll_interval):
        if (task_id or "").startswith("ERROR:") and not (model_path or "").strip():
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id, "已跳过（未启用）绑骨前检查：task_id 原样透传，未发起任何网络请求。该接口免费，打开 enable_api 只做兼容性检查。")
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        try:
            src, _kind, note = _resolve_input(task_id, model_path)
        except Exception as e:
            err = "输入源解析失败：{0}".format(e)
            return ("ERROR:" + err, err)
        try:
            data = _request_json(cfg, "POST", "/animations/rig-check", {"input": src},
                                 model_path=model_path if _kind == "local" else None)
            src = cfg.get("last_upload", src)
        except Exception as e:
            err = "绑骨前检查提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else None
            msg = (data.get("message") or data.get("msg") or "") if isinstance(data, dict) else ""
            err = "绑骨前检查提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        cid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not cid:
            return ("ERROR:绑骨前检查提交失败：响应缺少 task_id。", "绑骨前检查提交失败：响应缺少 task_id。")
        deadline = time.time() + int(wait_seconds)
        interval = max(1, int(poll_interval))
        status = "unknown"
        d = {}
        while time.time() < deadline:
            _check_interrupted()
            try:
                q = _request_json(cfg, "GET", "/tasks/" + cid)
            except Exception as e:
                err = "绑骨前检查查询失败（网络/配置）：{0}".format(e)
                return ("ERROR:" + err, err)
            if not isinstance(q, dict) or q.get("code") != 0:
                code = (q or {}).get("code") if isinstance(q, dict) else None
                err = "绑骨前检查查询失败：code={0}".format(code)
                return ("ERROR:" + err, err)
            d = q.get("data") or {}
            status = d.get("status") or "unknown"
            if status == "success":
                break
            if status in ("failed", "cancelled", "banned", "expired"):
                err = "绑骨前检查任务终态 {0}：error_code={1} error_message={2}".format(
                    status, d.get("error_code"), d.get("error_message", ""))
                return ("ERROR:" + err, err)
            _sleep_interruptible(interval)
        else:
            return ("ERROR:绑骨前检查等待超时（{0}s）：任务仍为 {1}；可用 check_task_id={2} 再查。".format(int(wait_seconds), status, cid),
                    "绑骨前检查等待超时（{0}s）：任务仍为 {1}".format(int(wait_seconds), status))
        out = d.get("output") or {}
        riggable = out.get("riggable")
        rig_type = out.get("rig_type") or ""
        info = "绑骨前检查完成：check_task_id={0}；riggable={1}；推荐骨架={2}；源={3}{4}".format(
            cid, riggable, rig_type or "未返回", src, ("；" + note) if note else "")
        if riggable is False:
            info += "；该模型不可绑骨，建议先修网格或换输出再试"
        return (src, info)


class TTTripoRig:
    """自动绑骨：POST /animations/rig（约 25 credits，异步）。
    spec 仅在 rig_type=biped 时生效，默认 mixamo（Blender / Kimodo / UE / Unity / VRM 生态通用）。
    建议前面接 TTTripoRigCheck 先免费验证兼容性。enable_api=false 时透传跳过。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    RIG_TYPES = ["biped", "quadruped", "hexapod", "octopod", "avian", "serpentine", "aquatic", "others"]
    SPECS = ["mixamo", "tripo", "actorcore", "unity", "unreal", "vrm"]
    RIG_MODELS = ["v3.0-20260909", "v2.5-20260210", "v1.0-20240301"]
    OUT_FORMATS = ["glb", "fbx"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "生成任务 UUID / file_token / 公网 URL；本地模型改用 model_path"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "model": (cls.RIG_MODELS, {"default": "v3.0-20260909", "tooltip": "人形推荐 v3.0；v1.0 仅双足但支持 90+ 预设动作；v2.5 用于非人形"}),
                "rig_type": (cls.RIG_TYPES, {"default": "biped", "tooltip": "others 仅 v3.0 支持"}),
                "spec": (cls.SPECS, {"default": "mixamo", "tooltip": "骨骼规范，仅 biped 生效：mixamo / tripo / actorcore / unity / unreal / vrm"}),
                "out_format": (cls.OUT_FORMATS, {"default": "glb"}),
                "model_path": ("STRING", {"default": "", "tooltip": "本地模型路径（≤150MB）；填了优先于 task_id"}),
            }
        }

    def run(self, task_id, enable_api, model, rig_type, spec, out_format, model_path):
        if (task_id or "").startswith("ERROR:") and not (model_path or "").strip():
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id, "已跳过（未启用）绑骨：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交绑骨任务（约 25 credits）。")
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        try:
            src, _kind, note = _resolve_input(task_id, model_path)
        except Exception as e:
            err = "输入源解析失败：{0}".format(e)
            return ("ERROR:" + err, err)
        rt = str(rig_type or "biped")
        if rt not in self.RIG_TYPES:
            err = "rig_type 无效：{0}（可选 {1}）。".format(rig_type, "/".join(self.RIG_TYPES))
            return ("ERROR:" + err, err)
        fmt = str(out_format or "glb").lower()
        if fmt not in self.OUT_FORMATS:
            err = "out_format 无效：{0}（可选 glb/fbx）。".format(out_format)
            return ("ERROR:" + err, err)
        payload = {"input": src, "model": model, "rig_type": rt, "out_format": fmt}
        if rt == "biped":
            payload["spec"] = spec if spec in self.SPECS else "mixamo"
        try:
            data = _request_json(cfg, "POST", "/animations/rig", payload,
                                 model_path=model_path if _kind == "local" else None)
            src = cfg.get("last_upload", src)
        except Exception as e:
            err = "绑骨提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else None
            msg = (data.get("message") or data.get("msg") or "") if isinstance(data, dict) else ""
            err = "绑骨提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        rid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not rid:
            return ("ERROR:绑骨提交失败：响应缺少 task_id。", "绑骨提交失败：响应缺少 task_id。")
        warn = ""
        if rt == "others" and model != "v3.0-20260909":
            warn = "；注意 rig_type=others 仅 v3.0 支持"
        info = "绑骨已提交：源={0}；rig_task_id={1}；model={2}；rig_type={3}；spec={4}（仅 biped 生效）；out_format={5}；预计约 25 credits{6}{7}".format(
            src, rid, model, rt, payload.get("spec", "—"), fmt, warn, ("；" + note) if note else "")
        return (rid, info)


class TTTripoAnimate:
    """预设动作：POST /animations/retarget（约 10 credits/条，最多 5 条，异步）。
    input 必须是**已绑骨**模型的任务 ID；animation（单条）与 animations（逗号分隔批量）二选一。
    animate_in_place 默认开（原地播放、引擎友好）；要保留根位移做镜头运动时关掉。
    enable_api=false 时透传跳过。"""

    CATEGORY = "TT"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("task_id", "调用信息")
    FUNCTION = "run"
    OUTPUT_NODE = False
    OUT_FORMATS = ["glb", "fbx"]
    BIPED_V30_PRESETS = ["preset:idle", "preset:walk", "preset:run", "preset:dive", "preset:climb",
                         "preset:jump", "preset:slash", "preset:shoot", "preset:hurt", "preset:fall", "preset:turn"]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "task_id": ("STRING", {"default": "", "tooltip": "已绑骨模型的 task_id（绑骨任务本身，或在其上继续执行的任务）"}),
                "enable_api": ("BOOLEAN", {"default": False}),
                "animation": ("STRING", {"default": "preset:idle", "tooltip": "单条预设，如 preset:idle / preset:walk / preset:run；v1.0 绑骨可用 90+ 条 preset:biped:*"}),
                "animations": ("STRING", {"default": "", "tooltip": "批量：逗号分隔最多 5 条（如 preset:idle,preset:walk,preset:run）；填了则忽略 animation"}),
                "out_format": (cls.OUT_FORMATS, {"default": "glb"}),
                "export_with_geometry": ("BOOLEAN", {"default": True, "tooltip": "关闭则只导出动画，不带几何体"}),
                "animate_in_place": ("BOOLEAN", {"default": True, "tooltip": "原地播放、去掉根位移（引擎/循环友好）；要保留位移做镜头运动时关掉"}),
            }
        }

    def run(self, task_id, enable_api, animation, animations, out_format, export_with_geometry, animate_in_place):
        if (task_id or "").startswith("ERROR:"):
            return (task_id, task_id[6:])
        if not enable_api:
            return (task_id, "已跳过（未启用）动画重定向：task_id 原样透传，未发起任何网络请求。打开 enable_api 后本阶段才提交（约 10 credits/条）。")
        cfg = _load_config()
        if not cfg["api_key"]:
            return ("ERROR:" + _no_key_msg(), _no_key_msg())
        src, kind = _source(task_id)
        if not src:
            err = "输入源无效或为空：本节点只接受已绑骨模型的 task_id。"
            return ("ERROR:" + err, err)
        if kind != "task_id":
            err = "输入必须是已绑骨任务 ID；当前是 {0}。本地模型请先跑绑骨拿到 task_id。".format(kind)
            return ("ERROR:" + err, err)
        fmt = str(out_format or "glb").lower()
        if fmt not in self.OUT_FORMATS:
            err = "out_format 无效：{0}（可选 glb/fbx）。".format(out_format)
            return ("ERROR:" + err, err)
        batch = [p.strip() for p in (animations or "").split(",") if p.strip()]
        if batch:
            if len(batch) > 5:
                err = "animations 最多 5 条，当前 {0} 条。".format(len(batch))
                return ("ERROR:" + err, err)
            payload = {"input": src, "animations": batch, "out_format": fmt,
                       "export_with_geometry": bool(export_with_geometry),
                       "animate_in_place": bool(animate_in_place)}
            label = ",".join(batch)
            n = len(batch)
        else:
            one = (animation or "").strip()
            if not one:
                err = "animation 为空：单条模式需要预设标识（如 preset:idle），或改用 animations 批量。"
                return ("ERROR:" + err, err)
            payload = {"input": src, "animation": one, "out_format": fmt,
                       "export_with_geometry": bool(export_with_geometry),
                       "animate_in_place": bool(animate_in_place)}
            label = one
            n = 1
        try:
            data = _request_json(cfg, "POST", "/animations/retarget", payload)
        except Exception as e:
            err = "动画提交失败（网络/配置）：{0}".format(e)
            return ("ERROR:" + err, err)
        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else None
            msg = (data.get("message") or data.get("msg") or "") if isinstance(data, dict) else ""
            err = "动画提交失败：code={0} msg={1}".format(code, msg)
            return ("ERROR:" + err, err)
        aid = ((data.get("data") or {}).get("task_id") or "").strip()
        if not aid:
            return ("ERROR:动画提交失败：响应缺少 task_id。", "动画提交失败：响应缺少 task_id。")
        info = "动画已提交：源={0}；anim_task_id={1}；动作={2}（{3} 条）；out_format={4}；in_place={5}；geometry={6}；预计约 {7} credits".format(
            src, aid, label, n, fmt, bool(animate_in_place), bool(export_with_geometry), 10 * n)
        return (aid, info)


NODE_CLASS_MAPPINGS = {
    "TTTripoSubmit": TTTripoSubmit,
    "TTTripoImageTo3D": TTTripoImageTo3D,
    "TTTripoMultiviewTo3D": TTTripoMultiviewTo3D,
    "TTTripoRigCheck": TTTripoRigCheck,
    "TTTripoRig": TTTripoRig,
    "TTTripoAnimate": TTTripoAnimate,
    "TTTripoRetopo": TTTripoRetopo,
    "TTTripoSmartUV": TTTripoSmartUV,
    "TTTripoSegment": TTTripoSegment,
    "TTTripoMeshComplete": TTTripoMeshComplete,
    "TTTripoConvert": TTTripoConvert,
    "TTTripoFetch": TTTripoFetch,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "TTTripoSubmit": "TT-Tripo 提交（文生3D）",
    "TTTripoImageTo3D": "TT-Tripo 提交（图生3D）",
    "TTTripoMultiviewTo3D": "TT-Tripo 提交（多视图生3D）",
    "TTTripoRigCheck": "TT-Tripo 绑骨前检查（免费）",
    "TTTripoRig": "TT-Tripo 自动绑骨",
    "TTTripoAnimate": "TT-Tripo 预设动作",
    "TTTripoRetopo": "TT-Tripo 重拓扑",
    "TTTripoSmartUV": "TT-Tripo SmartUV",
    "TTTripoSegment": "TT-Tripo 分件",
    "TTTripoMeshComplete": "TT-Tripo 分件补洞",
    "TTTripoConvert": "TT-Tripo 格式转换",
    "TTTripoFetch": "TT-Tripo 任务取回",
}
