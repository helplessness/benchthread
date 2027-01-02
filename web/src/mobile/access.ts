export const phoneLevels = {
  view: '仅查看',
  chat: '可以对话',
  continue: '对话和继续任务',
  agent: '使用智能体',
} as const;
export type PhoneAccess = keyof typeof phoneLevels;

export const phoneGrant = (access?: PhoneAccess) => phoneLevels[access || 'view'];


export const scopes = { session: '当前会话', workspace: '当前工作区', all: '全部本机工作区' } as const;
export type PhoneOptions = { scope: keyof typeof scopes; approvals: boolean; computer: boolean; screen: boolean; delete_sessions?: boolean };
export const baseOptions: PhoneOptions = {scope:'session', approvals:false, computer:false, screen:false};
export function grantLabel(options: PhoneOptions = baseOptions) {
  return [scopes[options.scope], options.approvals && '审批', options.delete_sessions && '删除会话', options.computer && '电脑操作', options.screen && '窗口画面']
    .filter(Boolean).join(' · ');
}
