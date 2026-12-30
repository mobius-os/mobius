// Made-up machines, people and handles for devicesSettings.fixture.jsx. None of
// them exists; nothing here is read from a real Möbius.
const now = () => Date.now() / 1000
const minutes = n => now() - n * 60

function hosts() {
  return [
    {
      id: 'h_0000000000000001', name: 'Studio workstation', paired: true, online: true, busy: true,
      platform: 'Linux-6.8-x86_64', runner_update_available: false, update_command: null, runner_managed: null,
      last_seen: minutes(0), created_at: minutes(9000), parallel_commands: true,
      active_commands: [{ id: 'c_build', state: 'running', created_at: minutes(2), started_at: minutes(2), timeout: 600, label: 'Build the website' }],
      recent_commands: [
        { id: 'c_test', finished_at: minutes(40), outcome: 'completed', exit_code: 0, label: 'Run the unit tests' },
        { id: 'c_df', finished_at: minutes(300), outcome: 'completed', exit_code: 0, label: 'Check free disk space' },
        // Finished before agents described their commands, so it has no name.
        { id: 'c_old1', finished_at: minutes(420), outcome: 'completed', exit_code: 1, label: null },
        { id: 'c_old2', finished_at: minutes(600), outcome: 'completed', exit_code: 0, label: null },
        { id: 'c_old3', finished_at: minutes(610), outcome: 'timed_out', exit_code: 124, label: null },
      ],
      disconnect_command: 'python3 ~/.mobius-connect/runner.py --uninstall',
    },
    {
      id: 'h_0000000000000002', name: 'Travel laptop', paired: true, online: true, busy: false,
      platform: 'Darwin-24.1-arm64', runner_update_available: false, update_command: null, runner_managed: null,
      last_seen: minutes(0), created_at: minutes(5000), parallel_commands: true,
      active_commands: [], recent_commands: [],
      disconnect_command: 'python3 ~/.mobius-connect/runner.py --uninstall',
    },
    {
      id: 'h_0000000000000003', name: 'Lab cluster login node', paired: true, online: false, busy: false,
      platform: 'Linux-5.14-x86_64', runner_update_available: true,
      update_command: 'curl -fsSL https://demo.example.org/api/connect/runner | python3 - --update',
      runner_managed: null, last_seen: minutes(190), created_at: minutes(20000), parallel_commands: false,
      active_commands: [], recent_commands: [{ id: 'c_squeue', finished_at: minutes(200), outcome: 'completed', exit_code: 0, label: 'List the queued jobs' }],
      disconnect_command: 'python3 ~/.mobius-connect/runner.py --uninstall',
    },
    {
      id: 'h_0000000000000004', name: 'Office desktop', paired: false, online: false, busy: false,
      platform: null, runner_update_available: false, update_command: null, runner_managed: null,
      last_seen: null, created_at: minutes(5), active_commands: [], recent_commands: [],
      disconnect_command: 'python3 ~/.mobius-connect/runner.py --uninstall',
    },
  ]
}

function pairing(id, name, seconds = 86400) {
  return {
    id, name, pairing_code: 'demo-code',
    expires_at: now() + seconds,
    install_command: 'curl -fsSL https://demo.example.org/api/connect/i/demo-code | sh',
    windows_install_command: 'irm https://demo.example.org/api/connect/w/demo-code | iex',
  }
}

const output = {
  c_build: { chunks: [{ seq: 0, text: 'vite v6.0.0 building for production...\ntransforming (812) src/main.jsx\n' }], has_more: false, output_complete: false },
  c_test: { chunks: [{ seq: 0, text: '........................................ [100%]\n412 passed in 38.2s\n' }], has_more: false, output_complete: true },
  c_df: { chunks: [{ seq: 0, text: 'Filesystem  Size  Used Avail Use% Mounted on\n/dev/nvme0n1p2  1.8T  1.1T  640G  64% /\n' }], has_more: false, output_complete: true },
  c_squeue: { chunks: [{ seq: 0, text: 'JOBID PARTITION NAME USER ST TIME NODES\n' }], has_more: false, output_complete: true },
}

const settingsAnswers = {
  '/settings': { claude_version: '2.1.0', codex_version: null, provider_plans: {}, helper_agents: {} },
  '/auth/providers/status': { claude: { authenticated: true, available: true }, codex: { authenticated: false }, gemini: { authenticated: false }, mobius: { authenticated: false } },
  '/theme': { css: '', bg: '#000000', mode: 'dark' },
  '/identity/summary': { status: 'linked', handle: 'sam-demo', avatar: null },
  '/apps/schedules': [],
  '/apps/': [],
  '/keys': { available: true, keys: [] },
  '/models/registry': { providers: {} },
  '/settings/background-agents': { rows: [{ provider: 'claude', enabled: true, model: null }] },
}

/** A fresh copy of the made-up Möbius; `answer` serves its /api requests. */
export function deviceFixture() { return {
  hosts: hosts(),
  outbound: {
    agent_access: true,
    connections: [
      { id: 'o_1', label: 'Rivera’s Möbius', target: 'rivera.example.net', status: 'active', online: true, agent: false, created_at: minutes(800) },
      { id: 'o_2', label: 'Build box', target: 'build.example.org', status: 'error', online: false, agent: false, created_at: minutes(3000) },
    ],
  },
  offers: {
    received: [{ id: 'r_1', from_handle: 'jordan-demo', from_host: 'jordan.example.com', agent: true, status: 'pending', received_at: minutes(30), expires_at: now() + 86400 }],
    sent: [{ id: 's_1', handle: 'casey-demo', agent: false, status: 'pending', delivered_to: 'casey.example.com', created_at: minutes(60), expires_at: now() + 86400 }],
  },
  grants: [
    { id: 'g_morgan_000000000000000001', label: 'demo.example.org', kind: 'account', recipient_handle: 'morgan-demo', status: 'active', full_access: false, stop_pending: false, directory_cleanup_pending: false, created_at: '2026-12-01T10:00:00Z' },
    { id: 'g_alex_00000000000000000002', label: 'demo.example.org', kind: 'account', recipient_handle: 'alex-demo', status: 'pending', full_access: false, stop_pending: false, directory_cleanup_pending: false, created_at: '2026-12-20T10:00:00Z' },
  ],
  shared: [
    { grant_id: 'shared_grant_000000000000001', name: 'Robin’s Möbius', origin: 'https://robin.example.com', owner_handle: 'robin-demo', status: 'invited', unread: true,
      open_url: 'https://robin.example.com/open', leave_url: 'https://robin.example.com/leave' },
    { grant_id: 'shared_grant_000000000000002', name: 'Team workspace', origin: 'https://team.example.org', owner_handle: 'lee-demo', status: 'accepted', unread: false,
      open_url: 'https://team.example.org/open', leave_url: 'https://team.example.org/leave' },
  ],

  // A test sets this to a request ("DELETE /connect/outbound/o_1") that answers 502.
  failing: null,
  // How long a pairing command it hands out works.
  pairingSeconds: 86400,
  // The grant an invitation answers with.
  invited: null,

  answer(method, path, url, body) {
    if (`${method} ${path}` === this.failing) return [502, {}]
    if (method === 'GET' && path === '/connect/hosts') return [200, { hosts: this.hosts }]
    if (method === 'POST' && path === '/connect/hosts') {
      const created = { ...pairing(`h_${Date.now().toString(16).padStart(16, '0').slice(-16)}`, body?.name || 'My machine') }
      this.hosts.push({ ...hosts()[3], id: created.id, name: created.name })
      return [200, created]
    }
    let match = path.match(/^\/connect\/hosts\/([^/]+)\/pairing$/)
    if (match) return [200, pairing(match[1], this.hosts.find(host => host.id === match[1])?.name || 'Machine', this.pairingSeconds)]
    match = path.match(/^\/connect\/hosts\/[^/]+\/commands\/([^/]+)\/output$/)
    if (match) {
      const view = output[match[1]]
      if (!view) return [404, { detail: 'No retained output.' }]
      const after = Number(url.searchParams.get('after') || 0)
      // As the server answers: from `after` on, and `next` is one past the last chunk.
      const chunks = view.chunks.filter(chunk => chunk.seq >= after)
      return [200, { ...view, chunks, next: chunks.length ? chunks.at(-1).seq + 1 : after }]
    }
    if (method === 'GET' && path === '/connect/outbound') return [200, this.outbound]
    if (method === 'GET' && path === '/connect/offers') return [200, this.offers]
    if (method === 'GET' && path === '/connect/browser-access') return [200, { grants: this.grants }]
    if (method === 'GET' && path === '/connect/browser-access/shared') return [200, { instances: this.shared }]
    if (method === 'GET' && settingsAnswers[path] !== undefined) return [200, settingsAnswers[path]]
    if (method === 'POST' && path === '/connect/browser-access/accounts') return [200, { grant: this.invited }]
    if (method !== 'GET') return [200, {}]
    return null
  },
} }
