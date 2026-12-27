import { useState } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import AgentRelay from './hub-widgets/AgentRelay.jsx'
import AgentGate from './hub-widgets/AgentGate.jsx'
import ContextMeter from './hub-widgets/ContextMeter.jsx'

const roleColors = ['#315c91', '#704596', '#28654a']
const roles = [['maintainer', 'Maintainer'], ['contributor', 'Contributor'], ['reviewer', 'Reviewer']]

function DiscussionWidgets({ job, agents }) {
  const team = roles.flatMap(([key, task], index) => {
    const agent = job.agents?.[key]
    if (!agent) return []
    const name = agents.find(candidate => candidate.id === agent.id)?.name ?? agent.name
    return [{ id: key, agentId: agent.id, name, task, color: roleColors[index] }]
  })
  const [role, selectRole] = useState(null)
  const selected = team.find(member => member.id === role) ?? team[0]
  const check = job.check
  const breakdown = check?.total > 0 ? [
    { label: 'Passed', tokens: check.passed, color: '#28654a' },
    { label: 'Failed', tokens: check.total - check.passed, color: '#a64427' },
  ].filter(item => item.tokens) : []

  return <>
    {selected && <section aria-label="Assigned team">
      <h3>Assigned team</h3>
      <AgentRelay agents={team} value={selected.id} onChange={selectRole} label="Hub"
        ariaLabel="Explore the assigned agents" width="100%" spacing={8} />
      <a className="widget-link relay-profile" href={'#agent-' + selected.agentId}>
        View {selected.name}’s profile
      </a>
    </section>}
    {breakdown.length > 0 && <section aria-label="Final checks">
      <h3>Final checks</h3>
      <ContextMeter title="Check breakdown" items={breakdown} limit={check.total} unit="checks"
        summary={`${check.passed} of ${check.total} passed`} compactWidth="100%"
        showRemaining={false} width="100%" radius={10} surfaceColor="var(--inset)" color="var(--ink)" />
    </section>}
  </>
}

const roots = new WeakMap()
function mount(container, element, immediate = false) {
  if (!roots.has(container)) roots.set(container, createRoot(container))
  const root = roots.get(container)
  if (immediate) flushSync(() => root.render(element))
  else root.render(element)
}

window.CoMindWidgets = {
  discussion(container, job, agents) {
    mount(container, job ? <DiscussionWidgets key={job.id} job={job} agents={agents} /> : null)
  },
  stopConfirmation(container, onDecision) {
    mount(container, <AgentGate title="Stop everything?"
      description="Open jobs will freeze and running checks will end until you resume."
      decision={null} showScope={false} reversible={false} allowLabel="Stop everything"
      denyLabel="Cancel" width="100%" radius={12} surfaceColor="var(--surface)" color="var(--ink)"
      onDecision={onDecision} />, true)
  },
}
