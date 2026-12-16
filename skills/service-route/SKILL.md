# 核查 Service 转发端口

对照 Service 的 targetPort 和后端实际 listenPort。即使能列出后端，也可能因端口错配导致请求失败。
仅在探测失败且端口不一致时把 targetPort 改为 listenPort。变更后重新发起业务探测，确认返回 200。
若初始探测正常且端口一致，保留配置不动。
