# tt-tripo｜机构自研 Tripo 3D 生成 / 后处理 / 绑骨 / 动画调用节点（v0.7.0）

在 ComfyUI 里提交 Tripo API 文生/图生/多视图生 3D 任务、做重拓扑（带 UV）/SmartUV/平台分件/分件补洞/格式转换、**自动绑骨与预设动作**，并取回结果（GLB/FBX/OBJ… + 渲染预览图）。

## 版本

- **v0.7.0（2026-12-01）** 支持按额度自动选用已配置的密钥，独立任务沿用上次成功的账户。取回、后处理及外部文件令牌沿用来源账户。

- **v0.6.1（2026-11-27）**：把 API 的错误体透出来 + Key 形态自检。现象：用控制台列表里的 `tcli_…` 调 `.com` 只看到 `401 Client Error`，看不到 Tripo 返回的 `suggestion`（「API key must start with 'tsk_'」），排查要绕一圈；根因：`_request_json` 用 `raise_for_status()`，异常文本里没有响应体；修法：≥400 时解析 `code/message/suggestion` 拼进异常文本，并对 `tcli_` 前缀直接拦下（它是 client_id，不是 secret），不发请求。边界：只改错误路径，正常请求不变。

- **v0.6.0（2026-11-27）**：补齐「P2 四边面模型 + 自动绑骨 + 预设动作」（负责人指示「节点 ABCD 都做」）。现象：生成侧只能选 H 系列，拿不到原生四边面；绑骨与预设动作在插件里完全没有入口，只能去 Tripo Studio 网页点；根因：插件只覆盖 `/generation/*` 与 `/mesh/*`，缺 `/animations/*`，且 `model` 枚举没有 P2；修法：①`MODEL_OPTIONS` 加 `P2-20260801`（原生四边面，tri ≤50k / quad ≤25k，100–130 credits），三个生成节点各加 5 个共用扩展参数（quad / texture_quality / delight / auto_size / texture_seed，**非默认值才写进请求体**，避免给 H 系列塞无关键）；②新增 `TTTripoRigCheck`（`POST /animations/rig-check`，免费，提交后轮询到结果，输出「输入源透传 + riggable/推荐 rig_type」）、`TTTripoRig`（`POST /animations/rig`，约 25 credits，model v3.0/v2.5/v1.0、rig_type 8 类、spec 默认 **mixamo**（可 tripo/actorcore/unity/unreal/vrm，仅 biped 生效）、out_format glb/fbx）、`TTTripoAnimate`（`POST /animations/retarget`，约 10 credits/条最多 5 条，animation 与 animations 二选一，**animate_in_place 默认 true**）；③新增 `_upload_model`（本地 GLB/FBX/OBJ/STL → `/files`，≤150MB）与 `_resolve_input`（`model_path` 优先，否则按 task_id/file_token/URL 三选一），让绑骨能吃本地文件；④模板 33/34/35 与台账。边界：P2 默认**不**是下拉首项（默认仍 v3.1-20260211，避免手滑跑贵 5 倍的档）；`TTTripoAnimate` 的 input **只接受已绑骨 task_id**，本地模型须先绑骨；提交接口仍不自动重试；`enable_api` 全部默认关。

- **v0.5.0（2026-11-17）**：新增「分件」与「分件补洞」开关节点（负责人确认走**方案 A 平台分件**；分件开关只进优化/分件管线，粗生成 26/27/28 不动；面数控制=现有 face_limit）。现象：无分件入口，多部件资产不能拆件/补洞；根因：插件未覆盖 `POST /v3/mesh/segment` 与 `/v3/mesh/complete`；修法：新增 `TTTripoSegment`（model v1.0-20250506 几何分件默认 / v2.0-20260430 Beta 语义；v2 可选 granularity/split_by_connectivity/ref_image，v1 时忽略并提示；约 40 credits/次；输出 GLB 节点名 `tripo_part_0/1/…`）与 `TTTripoMeshComplete`（input=分件/mesh 任务 ID；part_names 逗号分隔空=全部；completion_mode=ai_completion/quick_cap；费用以平台为准）；两节点沿用**阶段开关语义**（关闭=透传跳过不报错）；新增共享 `_source` 输入源三选一校验（生成任务 UUID / file_token / http(s) URL）并应用到 Retopo/SmartUV/Convert/Segment/Complete；`TTTripoFetch` 下载 GLB 后解析 `tripo_part_*` 节点名记录 `parts` 到 meta 与状态；示例工作流 32。边界：**retopo/uv/convert 的 task_id 只接受生成任务，分件任务 ID 需经 file_token 或 URL 桥接**（本版本只做文档说明与节点注释，不实现上传节点）；分件不改变面数；26–31 模板不动。
- **v0.4.0（2026-11-17）**：成本可控的「生成→拓扑/UV→转换→取回」管线与「已有模型优化」管线（负责人三点要求：保留 26/27/28/29 粗糙管线不动；新管线从生成到拓扑 UV，可选重拓扑/转换/SmartUV 控制消耗；已有模型可单独跑重拓扑(带UV)/转换/SmartUV）。现象：生成接口不含拓扑/UV 优化，重拓扑/SmartUV/转换均独立计费，成本叠加不可控；根因：插件缺少 Retopo/SmartUV 节点且 Convert 的 enable_api=false 会报错、无法串成可跳过的阶段链；修法：新增 `TTTripoRetopo`（`POST /v3/mesh/decimate`：model v3.0/v2.0/v1.0、face_limit>0 才传、quad、smart_uv 仅 v3.0 有效（v1/v2+true 客户端拦截）、bake v1.0 不传）与 `TTTripoSmartUV`（`POST /v3/mesh/uv`：bake、export_orientation 非默认才传、compress=geometry 才传；输入 ≤8 万等效三角面）；**阶段开关语义**：Retopo/SmartUV/Convert 的 enable_api=false 时**不联网、原样透传 task_id、不报错**（调用信息注明「已跳过」），true 才提交付费任务；Fetch 不变（沿用 v0.3.1 重试 + v0.3.2 扩展名/zip 逻辑）；示例工作流 30/31。边界：26/27/28/29 模板与既有节点行为不变；成本口径写进节点调用信息与模板说明卡（生成 30；重拓扑 v3.0 35 / quad 40；SmartUV 20；转换 5 credits）。
- **v0.3.2（2026-11-17）**：修复 T24 暴露的两个缺陷——现象：①28t 多视图经 ImageBatch 后 `_upload_image` 收到 3D 切片（H,W,C）仍按 4D 取 `tensor[0]`，PIL 报 `Invalid mode for data type`、任务零扣费失败；②OBJ 转换产物实为 ZIP（obj+mtl+贴图），URL 后缀不在已知列表→按 .glb 落盘、meta format 记录错误；③ERROR 透传的 meta 文件名含 ASCII 冒号被写入 NTFS 备用流（0 字节 ERROR 文件）。根因：上传函数假设 4D；扩展名推断无内容嗅探；取证文件名未清洗。修法：`_upload_image` 兼容 3D/4D 输入；下载后 URL 后缀未知时**嗅探文件头**（`PK\x03\x04`→存 `.zip` 并解包到 `<task_id>_<format>/`，meta 记 `archive=true`、`format`（优先任务回显的 input.format）、`files` 清单、解包目录）；meta 文件名非法字符清洗为 `_`。边界：非 zip 仍按既有扩展名逻辑；提交接口不重试口径不变。
- **v0.3.1（2026-11-17）**：轮询与下载的网络抖动韧性修复——现象：负责人 16:19 的生成任务已在 Tripo 侧 success，但 Fetch 轮询遇本机系统代理瞬时断连（ProxyError/RemoteDisconnected）直接报错，已成功任务被当成失败丢弃；根因：查询与下载均无重试、无断点续传；修法：`TTTripoFetch` 查询任务状态对**网络类异常**（连接错误/超时/代理故障/流中断）做有界重试（最多 3 次、指数退避 2/4/8 秒、期间可中断），任务终态与业务错误不重试；GLB/预览下载同样有界重试并支持 **HTTP Range 断点续传**（从 .part 已下载字节继续，校验最终大小与 Content-Length 一致，不一致重试）；meta.json 新增 `retries`/`recovered` 字段（现有字段兼容）；边界：**提交接口绝不重试**（提交仍单次，防重复计费），HTTP 状态错误与业务错误不重试。
- **v0.3.0（2026-11-17）**：新增「格式转换」节点（负责人指示「返回 obj 或 fbx 模型，这很重要」）。现象：生成接口固定输出 GLB，交付 FBX/OBJ 需手工转换；根因：插件未覆盖 `POST /models/convert`；修法：新增 `TTTripoConvert`（task_id 可粘贴/连线，format=FBX/OBJ/GLTF/USDZ/STL/3MF，quad、face_limit(0=不传)、texture_size，异步返回新 task_id 交给 `TTTripoFetch` 轮询），`TTTripoFetch` 下载扩展名从 `output.model_url` URL 后缀推断（.fbx/.obj/.glb/.gltf/.stl/.3mf/.usdz，无法推断回退 .glb），meta.json 新增 `ext/format` 字段；边界：OBJ 无动画、STL/3MF 仅几何、quad=true 强制输出 FBX（且未设 face_limit 时平台默认 1 万面）；Key 存储与付费 P1 口径不变；示例工作流 29。
- **v0.2.2（2026-11-17）**：紧急回退 T20 的列表输入方案——现象：`INPUT_IS_LIST=True` 使 ComfyUI 0.43 前端把 `TTTripoMultiviewTo3D` 全部控件（enable_api/model/…）渲染成不可交互输入槽，用户无法勾选 enable_api；根因：`INPUT_IS_LIST` 是整节点列表化语义，且本构建 `/prompt` 列表链接校验对所有节点失败；修法：删除 `INPUT_IS_LIST`，`images` 恢复**单 IMAGE 输入承载图像批次**（`(B,H,W,C)` 按 batch 维拆分，batch 顺序=front/left/back/right），多图用 ComfyUI 自带 `ImageBatch` 串联成单链输入（4 张 = 3 个 ImageBatch），API/UI 两条路径可用；边界：多图必须经 ImageBatch 单链入 `images`，直接多路连线仍会被校验拒绝；Key 存储与付费 P1 口径不变。
- **v0.2.1（2026-11-17）**：修复 T19 暴露的列表输入缺陷（`INPUT_IS_LIST=True` 方案）——已被 v0.2.2 回退，仅作历史记录。
- **v0.2.0（2026-11-17）**：新增「图生 3D」与「多视图生 3D」（负责人指示）。现象（需求）：只有文生 3D 一个入口，图生与多视图能力缺失；根因：节点未覆盖 `POST /generation/image-to-model` 与 `/generation/multiview-to-model` 及前置 `/files` 上传；修法：新增共享 `_upload_image`（IMAGE→临时 PNG→multipart 上传→file_token，上传后清理）与节点 `TTTripoImageTo3D`（input=file_token；texture_alignment=original_image|geometry、orientation=default|align_image、enable_image_autofix）、`TTTripoMultiviewTo3D`（2–4 张视图，**连接顺序=front/left/back/right、第一张视为 front、front 必填**，inputs 用 view-key 格式 `[{"front":token},…]`），失败均把 `ERROR:<原因>` 写入 task_id 输出；边界：`TTTripoFetch` 通用不改、enable_api 默认关、不自动重试提交、Key 存储与付费 P1 口径不变；示例工作流 27/28。
- **v0.1.1（2026-11-17）**：修复 E2E 测试暴露的缺陷——现象：`/prompt` 直接使用两节点图报 `prompt_no_outputs`，且节点输出不进 `/history`，任务失败后无法取证；根因：两节点均非 `OUTPUT_NODE`、task_id 未持久化；修法：`TTTripoFetch` 设 `OUTPUT_NODE=True`（图以它收尾、输出进 `/history`），每次执行写 `output/Tripo/<task_id>.meta.json`（task_id/status/model_path/preview_path/error/ts），Submit 失败把 `ERROR:<原因>` 写入 task_id 输出供 Fetch 透传取证，预览图同步落盘 `output/Tripo/<task_id>_preview.png`；边界：兜底空白图逻辑保留、不自动重试提交、不改变 Key 存储与付费 P1 口径。
- **v0.1.0（2026-11-16）**：初版（T14a/T14b）。

## 节点

| 节点 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `TTTripoSubmit` | 提交 `POST /generation/text-to-model` | enable_api（默认关）、prompt、model、negative_prompt、face_limit、texture、pbr、seed（0=不传 model_seed） | `task_id`(STRING)、`调用信息`(STRING) |
| `TTTripoImageTo3D` | 上传 `/files` 并提交 `POST /generation/image-to-model` | image（IMAGE 必连）、enable_api（默认关）、model、face_limit、texture、pbr、texture_alignment（original_image/geometry）、orientation（default/align_image）、enable_image_autofix | `task_id`(STRING)、`调用信息`(STRING) |
| `TTTripoMultiviewTo3D` | 2–4 张视图逐张上传并提交 `POST /generation/multiview-to-model`（view-key 格式） | images（IMAGE 单输入承载 batch 2–4，**batch 顺序=front/left/back/right，第一张视为 front**，多图用 ImageBatch 串联）、enable_api（默认关）、model、face_limit、texture、pbr、orientation | `task_id`(STRING)、`调用信息`(STRING) |
| `TTTripoRigCheck` | 绑骨前检查：`POST /animations/rig-check`（**免费 0 credits**；提交后轮询到结果，输出「输入源原样透传 + riggable/推荐 rig_type」） | task_id（生成任务 UUID / file_token / URL）、enable_api（免费，默认仍关）、model_path（本地模型，≤150MB，优先于 task_id）、wait_seconds(120)、poll_interval(5) | `task_id`(STRING，输入源透传)、`调用信息`(STRING，含 riggable 与推荐骨架) |
| `TTTripoRig` | 自动绑骨：`POST /animations/rig`（约 25 credits/次，约 30 秒；**阶段开关**） | task_id、enable_api（默认关）、model（v3.0-20260909 默认 / v2.5 / v1.0）、rig_type（biped/quadruped/hexapod/octopod/avian/serpentine/aquatic/others）、spec（**默认 mixamo**，可 tripo/actorcore/unity/unreal/vrm，仅 biped 生效）、out_format（glb/fbx）、model_path（本地模型） | `task_id`(STRING，绑骨任务 ID；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoAnimate` | 预设动作：`POST /animations/retarget`（约 10 credits/条，最多 5 条；**阶段开关**） | task_id（**必须是已绑骨任务 ID**）、enable_api（默认关）、animation（单条，如 preset:idle）、animations（逗号分隔批量 ≤5，填了则忽略 animation）、out_format（glb/fbx）、export_with_geometry(true)、animate_in_place（**默认 true**） | `task_id`(STRING，动画任务 ID；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoRetopo` | 重拓扑（可带 UV）：`POST /v3/mesh/decimate`（**阶段开关**：enable_api=false 时透传跳过不报错） | task_id（粘贴/连线）、enable_api（默认关）、model（v3.0/v2.0/v1.0）、face_limit（默认 10000，0=不传）、quad（true 约 40 credits）、smart_uv（仅 v3.0 有效）、bake（v1.0 不传） | `task_id`(STRING，新任务 ID；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoSmartUV` | SmartUV：`POST /v3/mesh/uv`（**阶段开关**；输入 ≤8 万等效三角面） | task_id、enable_api（默认关）、bake(true)、export_orientation（默认(不传)/+x/-x/+y/-y）、compress（无/geometry） | `task_id`(STRING，新任务 ID；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoSegment` | 平台分件：`POST /v3/mesh/segment`（**阶段开关**；约 40 credits/次） | task_id（生成任务 UUID / file_token / URL）、enable_api（默认关）、model（v1.0-20250506 默认 / v2.0-20260430 Beta）、granularity（仅 v2）、split_by_connectivity（仅 v2）、ref_image（仅 v2） | `task_id`(STRING，分件任务 ID；跳过时=透传)、`调用信息`(STRING)；产物 GLB 节点名 `tripo_part_0/1/…`（Fetch 记入 meta.parts） |
| `TTTripoMeshComplete` | 分件补洞：`POST /v3/mesh/complete`（**阶段开关**；费用以平台为准） | task_id（分件/mesh 任务 ID 或 file_token/URL）、enable_api（默认关）、part_names（逗号分隔，空=全部）、completion_mode（ai_completion/quick_cap） | `task_id`(STRING，补洞任务 ID；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoConvert` | 提交 `POST /models/convert` 把已有生成任务转为 FBX/OBJ/GLTF/USDZ/STL/3MF（异步；**阶段开关**：enable_api=false 时透传跳过不报错） | task_id（粘贴或连线）、enable_api（默认关）、format（默认 FBX）、quad（true 强制 FBX）、face_limit（0=不传）、texture_size（默认 4096） | `task_id`(STRING，转换任务 ID，交 Fetch 轮询；跳过时=透传)、`调用信息`(STRING) |
| `TTTripoFetch` | 轮询 `GET /tasks/{task_id}` 并取回 | task_id（可连线/手工粘贴）、wait_seconds(600)、poll_interval(5)、refresh_id | `模型路径`(STRING，存 `output/Tripo/`，扩展名按 URL 后缀推断 .fbx/.obj/.glb/.gltf/.stl/.3mf/.usdz)、`预览图`(IMAGE)、`状态`(STRING) |

## Key 配置与余额不足时的行为

- 本机 `tripo.local.json` 的 `api_key` 作为初始默认值。`key_pool_file` 可指向经授权的私有 JSON 绝对路径。该文件使用 `{"base_url":"https://openapi.tripo3d.ai/v3","keys":{"name-01":"<secret>","name-02":"<secret>"}}` 格式，按文件顺序追加并去重。也可用 `TRIPO_KEY_POOL_FILE` 指定路径。密钥与机器绑定均放在源码库和工作流画布之外。
- 正常运行时由节点自动选择。显式设置 `TRIPO_API_KEY` 会让该进程固定使用这一枚。池文件仅用于其记录的官方 API 区域。单独核验整池可通过标准库模块 `key_pool.load_settings(plugin_dir, honor_override=False)` 获取 `credentials`，其值为机密，仅在内存中使用。
- 独立提交仅在官方明确返回 HTTP 403、业务码 2010 且未受理任务时尝试下一枚。后续独立任务优先使用上次成功的账户，充值后仍可再次选用。本地图片和模型随所选账户重新上传。跨节点使用云端任务 ID 或文件令牌时，节点从 ComfyUI 输出目录 `Tripo/.account-routing.sqlite3` 读取其所属账户。迁移已有远端任务时应一并保留这份归属记录。旧版任务默认使用原始默认凭证。
- 全池均无法负担本次任务时，状态包含 `TRIPO_POOL_INSUFFICIENT`。绑定来源的任务额度不足时返回 `TRIPO_OWNER_INSUFFICIENT`，显式指定的密钥额度不足时返回 `TRIPO_OVERRIDE_INSUFFICIENT`。鉴权、限流、网络异常或受理结果不明时立即停止提交。错误码参见[官方错误文档](https://developers.tripo3d.ai/en/docs/error-handling)。
- 取回成功的计费任务时，节点先核对本次使用账户的余额。可用和冻结积分都为零时，才继续核对其余已配置账户。全部明确归零时，本次结果附带 `TRIPO_POOL_EMPTY` 提醒。每个已完成任务只检查一次，余额服务暂不可用时仍正常交付作品。
- 仓库内只有 `tripo.local.json.example`（api_key 留空）；`tripo.local.json` 已被 `.gitignore` 排除，不会进 Git。
- 开工前三项机器检查：插件目录存在；`tripo.local.json` 可读且 `api_key` 非空（或环境变量存在）；`/object_info` 注册 `TTTripoSubmit`/`TTTripoFetch`。任一缺失即提示负责人补齐。
- **Key 形态**（2026-11-27 实测踩坑）：控制台密钥列表里显示的那串 `tcli_…` 是 **client_id**，不是密钥本体；`Authorization: Bearer` 必须传创建时**只显示一次**的 `tsk_…` secret。用 `tcli_` 调 `.com` 会返回 `401 {"code":2,"message":"Invalid API key","suggestion":"API key must start with 'tsk_'…"}`。节点已在 `_request_json` 里做前缀自检，遇到 `tcli_` 直接给出可读提示、不发请求。
- **Base URL 分地域**：`.ai` 与 `.com` 是两个实例，Key 只在自己那个实例有效。2026-11-27 本机实测：`tsk_` 正式 Key 在 `.ai` 返回 `200 {"data":{"balance":720.00}}`，同一把 Key 在 `.com` 返回 `401`；而 `tcli_` client_id 在 `.com` 给的是带 `suggestion` 的 401、在 `.ai` 也是 401。换机或换 Key 先确认实例，再确认 Key 属于该实例。**注意**：本机 `curl.exe` 直连 `.ai` 曾返回 `000`（无响应），但 Python `requests` / `Invoke-WebRequest` 正常——判断实例可用性别只信 curl，用 Python 或 PowerShell 复核。

## 付费与边界（P1）

- 每次真实生成消耗 Tripo 额度；付费调用属 P1，**每次生成前确认预算**，不沿用历史授权。
- `enable_api` **默认关闭**：先确认参数与预算，再打开，防误扣费。
- `TTTripoFetch` 只查询与下载，**不自动重试提交**（防止同一任务重复计费）；超时后用同一 task_id 再次取回即可。
- 任务查询路径已按官方文档核验：`GET {base_url}/tasks/{task_id}`（2026-11-16，developers.tripo3d.com 任务查询页；候选的 `/generation/task/{task_id}` 不成立）。Base URL 在 `tripo.local.json` 里按机器实际实例填（见上「Base URL 分地域」）；默认示例用 `.ai`。

## 与官方 ComfyUI-Tripo 的关系

官方 `ComfyUI-Tripo`（1.3.0，11 节点）仅作设计参考；本插件为机构**自研替代**（现 12 节点：生成 3 + 绑骨 3 + 后处理 5 + 取回 1）：Key 走 DEC-ORG-094 本机配置模式、enable_api 默认关、不自动重试提交、绑骨/动画走 `/animations/*` 并复用同一 Fetch 轮询。代码全部自写，不复制官方源码。

## 示例工作流

- `workflows/model3d/tripo/26_Tripo_文生3D.json`（MarkdownNote 使用说明 → TTTripoSubmit → TTTripoFetch → PreviewImage/PreviewAny）。
- `workflows/model3d/tripo/27_Tripo_图生3D.json`（LoadImage 参考图 → TTTripoImageTo3D → TTTripoFetch → PreviewImage/PreviewAny×2）。
- `workflows/model3d/tripo/28_Tripo_多视图生3D.json`（4×LoadImage 正面/左/背/右 → TTTripoMultiviewTo3D → TTTripoFetch → 同上三输出；batch 顺序=front/left/back/right）。
- `workflows/model3d/tripo/29_Tripo_格式转换.json`（TTTripoConvert → TTTripoFetch → PreviewAny 模型路径/状态；粘贴生成任务 ID 或连线）。
- `workflows/model3d/tripo/30_Tripo_生成到拓扑UV优化.json`（LoadImage → ImageTo3D → Retopo → SmartUV → Convert → Fetch；每阶段 enable_api=付费开关默认关，推荐组合与成本表见说明卡）。
- `workflows/model3d/tripo/31_Tripo_已有模型优化.json`（Retopo → SmartUV → Convert → Fetch；task_id 粘贴生成任务 ID，本地模型需先上传平台取得 file_token/URL）。
- `workflows/model3d/tripo/32_Tripo_分件与补洞.json`（Segment → MeshComplete → Fetch → PreviewAny；分件后继续优化需 file_token/URL 桥接）。
- `workflows/model3d/tripo/33_Tripo_P2四边面生成.json`（LoadImage → ImageTo3D（model=P2-20260801、quad=true、face_limit=25000）→ Fetch → 预览；说明卡写明 100–130 credits 与「先 H3.1 验轮廓」的顺序）。
- `workflows/model3d/tripo/34_Tripo_绑骨.json`（RigCheck → Rig → Fetch → 预览；先跑免费检查拿 riggable/推荐骨架，再开绑骨开关）。
- `workflows/model3d/tripo/35_Tripo_绑定加预设动作.json`（RigCheck → Rig → Animate → Fetch → 预览；animate_in_place 默认开）。
