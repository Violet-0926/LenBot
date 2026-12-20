# 图片守卫 · 接口示例

此目录用于演示待评审的 LenBot 插件接口，不是已发布的社区插件。官方 0.4.0 不具备 on_message 和 Invocation.recall_message。即使宿主版本高于 0.4.0，也需要先核对这两个接口是否已合入。

使用时在独立测试实例中将本目录放入 plugins/imageguard，启用时只选择具备管理权限的测试群。默认拦截列表为空。在 blocked_ids 逐条填写 OneBot 图片段 file 中不带扩展名的 32 位十六进制标识；exempt_uids 填写带 onebot: 前缀的豁免账号。

命中时接管整条消息并尝试撤回，文字和其他图片也会一并撤回。请先确认样本标识可靠。只申请 moderate，不下载图片，不访问历史，也不会在结果不确定时重复撤回。仅用于验证公开接口，不包含个人版的本地图像库、感知哈希和后台扫描。

离线测试：在包含接口的源码环境中于此目录执行 python -m pytest --confcutdir=tests tests。测试只调整临时副本的版本下限，不会接入真实群聊。许可证 AGPL-3.0-or-later。
