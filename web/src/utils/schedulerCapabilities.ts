export const schedulerHelp = {
  supervisor: '主助手按需委派，负责核查和汇总。',
  chain: '复杂任务可分步接力，简单问题直接处理。',
  swarm: '可拆分的复杂需求会主动分工，简单问题直接处理。',
  auto_swarm_builder: '复杂需求由 Swarms 设计分工，简单问题直接处理。',
} as const;

export function restoredSchedulerMode(metadata?: Record<string, unknown>) {
  const mode = metadata?.scheduler_mode;
  return mode === 'chain' || mode === 'swarm' || mode === 'auto_swarm_builder' ? mode : 'supervisor';
}

export function autoSwarmAvailability(capabilities?: Record<string, unknown>) {
  const modes = capabilities?.schedulerModes as Record<string, unknown> | undefined;
  const auto = modes?.auto_swarm_builder as { available?: unknown; reason?: unknown } | undefined;
  return {
    available: auto?.available === true,
    reason: auto?.available === true ? '' : typeof auto?.reason === 'string' && auto.reason
      ? auto.reason : '尚未确认自动群体构建可用，请刷新执行引擎列表。',
  };
}
