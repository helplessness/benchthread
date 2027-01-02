import {afterEach, describe, expect, it} from 'vitest';
import {agentDisplayLabel} from '../components/composer/executionLabels';
import {researchAgentLabel} from './userFacingLabels';
import {getTeamCatalogEntries, hydrateTeamCatalog, isFrontendHiddenAgent, resolveExecutionAgentName,
  toVisibleTeamAgentName, usesFixedScheduler} from './teamRegistry';

describe('registered teams only', () => {
  const team = {key:'record', runtime_agent:'record_assistant', visible_agent_name:'record_team',
    display_name:'记录组', workers:[{name:'reader', peer_whitelist:['checker']}]};
  afterEach(() => hydrateTeamCatalog([]));
  it('takes labels, aliases and worker scope from the workspace and retires unloaded entries', () => {
    expect(getTeamCatalogEntries()).toEqual([]);
    hydrateTeamCatalog([team]);
    expect(toVisibleTeamAgentName(team.runtime_agent)).toBe(team.visible_agent_name);
    expect(agentDisplayLabel(team.visible_agent_name)).toBe(team.display_name);
    expect(researchAgentLabel(team.runtime_agent)).toBe(team.display_name);
    expect(isFrontendHiddenAgent(team.runtime_agent)).toBe(true);
    expect(resolveExecutionAgentName(team.visible_agent_name, team.runtime_agent)).toBe(team.runtime_agent);
    expect(usesFixedScheduler(team.runtime_agent)).toBe(true);
    expect(getTeamCatalogEntries()[0].workers?.[0].peer_whitelist).toEqual(['checker']);
    hydrateTeamCatalog([{...team,available:false}]);
    expect(toVisibleTeamAgentName(team.runtime_agent)).toBe(team.runtime_agent);
    expect(usesFixedScheduler(team.runtime_agent)).toBe(false);
    hydrateTeamCatalog([]);
    expect(getTeamCatalogEntries()).toEqual([]);
    expect(isFrontendHiddenAgent('paper_auto_coordinator')).toBe(false);
    expect(usesFixedScheduler('protein_orchestrator')).toBe(false);
    expect(usesFixedScheduler('manager')).toBe(true);
  });
});
