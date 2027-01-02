import { getTeamCatalogEntryByAgentName } from '../../utils/teamRegistry';

export const reasoningEffortOptions: Array<'minimal' | 'low' | 'medium' | 'high'> = ['minimal', 'low', 'medium', 'high'];
export const reasoningEffortLabel = (effort: string) => {
  const labels: Record<string, string> = {
    none: '关闭',
    minimal: '极简',
    low: '低',
    medium: '中',
    high: '高',
    xhigh: '极高',
  };
  return labels[effort] || effort;
};
export const agentDisplayLabel = (agentName: string) => {
  const labels: Record<string, string> = {
    build: '构建模式',
    plan: '计划模式',
    manager: '团队编排',
  };
  return labels[agentName] || getTeamCatalogEntryByAgentName(agentName)?.display_name || agentName;
};
