# LenBot 0.4.0 · Windows x64 自用版

这个目录是基于**官方 LenBot 0.4.0 Windows x64 发布包**的自用补丁快照。分支原先的 0.2.7 源代码和提交仍保留；从分支根目录直接编译不会得到这套 0.4.0 包。

## 包含什么

- `patches/`：当前 0.4.0 的 154 项有效补丁。包括私聊主动发言、回复及表情提醒、参与频率界面、语音接管与投递，以及插件「未启用」误报修复。只在匹配原始文本时重放；旧版本废弃补丁不包含在内。
- `overlay/instance/plugins/`：哔哩哔哩 1.5.1+local.2、天气 1.1.0、图片守卫 1.0.2、晚安曲和语音回应 的自用源代码；包括直播静默到期和天气定时重试修复。
- `overlay/instance/personas/companion/`：非官方嘉然角色扮演人设，包括称呼、语气、边界、示例和知识文档。`media-reference/` 保留表情索引供参考，不默认安装缺少素材的索引。
- `desktop/`：当前 Electron 桌面壳的文本源文件，仅供参考。没有打包桌面壳的二进制、图标、SnowLuma、用户目录或该机的启动项。

不包含真实群和账号配置、凭据、聊天记录、记忆库、插件数据、头像、表情 GIF 或生日语音。自己有权使用的头像和表情可从人设面板导入；启用语音插件前请先设置自己的音频文件。插件须在新实例里配置、安装依赖并选择使用的场景，不会预先订阅或向任何群发送消息。

## 本次更新

- B 站插件：在房间设置中打开「推送主播本人弹幕」。直播时每场首条即时发送，未开播或轮播时按北京时间每天计算首条，其余每两分钟合并。可独立开启「首条弹幕 @全体成员」，两项默认都关闭。需要登录并允许账号读取，断线期间不补发。详见[插件说明](overlay/instance/plugins/bilibili/README.md)。
- 记忆整理（188–192）：保留原触发条件，每批最多 50 条，成功提交才推进进度。历史过长或连续失败时单独整理，避免重复传入大段历史。仅对未指定快速档、继承 high 的 DeepSeek 兼容聊天整理请求改用 low，不改主聊天和语义脉冲。
- 自动压缩（193–195）：原文仍能放入窗口时，给回复预留回合时限的一半，最多 40 秒；剩余可用于压缩的时间不足 5 秒则跳过。超窗必需的压缩和手动压缩不受这个限制。

## 之前的改动

- 配置恢复、长图分块、同协议模型切换、工具和记忆上下文限额、语义脉冲预算、网络恢复和模型异常回包处理。
- 面板新增三种主题、刷新入口和资源版本校验，打开现场聊天时自动定位最新消息。各项变更以 patches/patches.json 的 id 和 old/new 为准，编号不连续是因为已剔除失效补丁。
- 天气巡检仅在近期活跃的场景提醒重要变化。晚安曲需自备有权使用的音源，放入插件的 audio 目录，安装 ffmpeg 到 PATH 或配置完整路径；默认要求群内实际 @。
- 图片守卫依赖本分支的接口，不能单独装到官方 0.4.0。请自行在插件 banned 目录放置样本，仅在有管理权限的目标群启用。相似匹配可能误撤，先在测试群校准阈值。
- 不包含禁图样本、音源、转码缓存、补丁备份和本地维护日志。不要将运行实例整个复制到此仓库。

## Windows ZIP

使用 GitHub Actions 的 **Personal Windows x64** 工作流，下载对应运行的 `lenbot-0.4.0-personal-windows-x64` artifact。工作流使用官方 `v0.4.0` ZIP、校验 SHA-256、重放补丁，再覆盖允许公开的插件和人设文件；不会读取运行中的实例，也不会创建 GitHub Release。

也可用 Python 3.11+ 在干净目录重现同一构建。先从 `lendevs/LenBot` 的 `v0.4.0` Release 下载 `lenbot-0.4.0-windows-x64.zip`，再从仓库根目录运行：

```powershell
python personal/windows-0.4.0/build.py lenbot-0.4.0-windows-x64.zip lenbot-0.4.0-personal-windows-x64.zip
```

把结果解压到新目录并运行 `run.cmd` 进行首次配置。不要直接覆盖已有 `instance`。升级官方包以后先用 `patches/reapply.py --check --root <部署目录>` 检查；这份补丁只对 0.4.0 底包验证过。

## 离线回归

解压新构建的 ZIP 后，在仓库根目录新开 PowerShell 执行（替换解压路径）。先用 uv 将导入插件所需的 qrcode 装到临时目录，不修改宿主；依赖已备好时可跳过安装步骤。测试加载本目录的插件源码和包内打过补丁的宿主，不调用真实模型、不连接直播间、不发群消息。

```powershell
$python = "<解压目录>\releases\0.4.0\python\python.exe"
$env:PYTHONPATH = Join-Path $env:TEMP "lenbot-040-test-deps"
uv pip install --python $python --target $env:PYTHONPATH "qrcode>=8.2,<9"
& $python -B -X utf8 -m unittest discover -s personal/windows-0.4.0/tests
```
