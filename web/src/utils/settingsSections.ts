export type SettingsSection = 'account' | 'storage' | 'general' | 'mobile' | 'notifications' | 'research' | 'models' | 'rsi' | 'collaboration' | 'structure' | 'knowledge' | 'mcp' | 'desktop' | 'feishu' | 'websearch' | 'internet-content';
export const settingsGroups = ['应用偏好', '任务与研究', '服务与集成'] as const;
const sections: { id: SettingsSection; label: string; detail: string; group: typeof settingsGroups[number] }[] = [
  { id: 'general', label: '常规', detail: '界面与交互、聊天输入、下一条消息建议', group: '应用偏好' },
  { id: 'account', label: '账号与安全', detail: '当前账号与登录密码', group: '应用偏好' },
  { id: 'storage', label: '存储空间', detail: '清理空间、缓存、日志、已删除会话、工作区与回收站、云端容量', group: '应用偏好' },
  { id: 'notifications', label: '通知', detail: '任务完成提醒', group: '应用偏好' },
  { id: 'mobile', label: '移动访问', detail: '手机扫码、局域网与已连接设备', group: '应用偏好' },
  { id: 'research', label: '自主研究', detail: '科研建议、后台频率、用量与成本、科研动态和通知', group: '任务与研究' },
  { id: 'models', label: '订阅与模型', detail: '模型与执行、模型供应商、订阅、授权、额度、Go、OpenCode、Codex、ChatGPT、Ollama、LM Studio、llama.cpp、推理、调度与验证', group: '任务与研究' },
  { id: 'rsi', label: 'RSI 自我改进', detail: '自动改进、仅观察、策略改进、目标对照、经验学习与回滚', group: '任务与研究' },
  { id: 'collaboration', label: '协作与 Agent', detail: '办公室与调度', group: '任务与研究' },
  { id: 'structure', label: '三维结构', detail: 'Mol* 与 Agent 视图', group: '任务与研究' },
  { id: 'knowledge', label: '本体知识', detail: '知识源与工作区本地经验', group: '任务与研究' },
  { id: 'mcp', label: 'MCP 服务', detail: '连接与远程工具', group: '服务与集成' },
  { id: 'desktop', label: 'Artifact 文件服务', detail: '远端服务与 MCP 绑定', group: '服务与集成' },
  { id: 'websearch', label: '网页搜索', detail: 'SearXNG 与 Brave Search', group: '服务与集成' },
  { id: 'internet-content', label: '互联网渠道', detail: '内容读取与渠道检查', group: '服务与集成' },
  { id: 'feishu', label: '飞书接入', detail: '机器人与任务通知', group: '服务与集成' },
];

export const availableSettingsSections = (hasAccount: boolean, hasWorkspace: boolean, mobile = false) => sections.filter(({id}) => (
  (id !== 'account' || hasAccount) && (id !== 'knowledge' || hasWorkspace) && (id !== 'mobile' || mobile)
));

export const isSettingsSection = (value: unknown): value is SettingsSection => sections.some(({id}) => id === value);
