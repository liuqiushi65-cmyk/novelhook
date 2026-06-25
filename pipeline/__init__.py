"""小说营销视频流水线 · 轻量编排骨架。

模块：
  router  —— 模型路由层（OpenAI 兼容多 provider 适配器）
  prompts —— 各步骤 system prompt
  textseg —— 小说章节解析与滑窗
  agents  —— locate / extract / rewrite 三步（接路由）
  run     —— CLI 入口（单本/批量：locate → extract → rewrite）
"""
