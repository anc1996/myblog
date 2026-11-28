"""
全站 AI 创作助手与多页面内容生成核心应用 (content_ai)。

采用三层解耦架构：
1. engine/: 与具体业务页面解耦的渠道路由、SSRF 防护、大模型驱动、超长文采样与本地兜底；
2. models / registry / presets / text_extractor / ratelimit: 加密渠道池、站点路由、提示词模板、
   页面适配器注册表、多积木纯文本提取器与轻量 Redis 限流；
3. services.py: 统一权限校验、模板继承解析与受控 AI 编排。
"""
