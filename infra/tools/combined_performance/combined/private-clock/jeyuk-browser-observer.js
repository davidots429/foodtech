// Test harness, installed only in a disposable local synthetic page.
(() => {
  const fetchReal = window.fetch.bind(window);
  const observations = {};
  let lastAbsent = null, lastAbsentRendererNs = null;
  const rendererNs = () => Math.round(performance.now() * 1000000);
  const documentEpoch = crypto.randomUUID();
  let current = null;
  const processLabel = { INSUFFICIENT_DATA: '표본 대기', NORMAL: '정상', WARNING: '경고', FAILED: '실패' };
  const ms = () => Math.floor(performance.timeOrigin + performance.now());
  const sample = () => {
    const root = document.getElementById('root');
    if (document.visibilityState !== 'visible' || !root || !current) return;
    const state = processLabel[current.processStatus];
    if (!state || !current.requestId || !Number.isInteger(current.sampleSecond)) return;
    const nodes = [...root.querySelectorAll(`div[role=${current.expectedRole}] > p`)].filter(p => {
      const style = getComputedStyle(p);
      const visible = p.getClientRects().length && style.visibility === 'visible' && Number(style.opacity) > 0;
      const match = visible && p.innerText.match(/^현재 공정 (\S+) · 작업 상태 .+? · 마지막 처리 표본 (\d+)초(?:\s|$)/);
      return match && match[1] === state && Number(match[2]) === current.sampleSecond;
    });
    if (nodes.length !== 1 || observations[current.sampleSecond]) return;
    observations[current.sampleSecond] = { ...current, renderedRole: current.expectedRole, firstPaintMs: ms(), firstVisibleRendererNs: rendererNs(), documentEpoch, foreground: true,
      lastAbsentMs: current.sampleSecond === window.fixtureSample ? lastAbsent : null,
      lastAbsentRendererNs: current.sampleSecond === window.fixtureSample ? lastAbsentRendererNs : null };
  };
  window.fetch = async (input, init) => {
    const response = await fetchReal(input, init);
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin === location.origin && url.pathname === '/api/customer/cooking-jobs/' + window.fixtureJob) {
      current = null;
      if (!response.ok) return response;
      const {job} = await response.clone().json();
      if (job.job_id !== window.fixtureJob) throw Error('unexpected job');
      const processStatus = job.process_assessment_status;
      const expectedRole = processStatus === 'FAILED' || ['FAILED', 'SAFETY_HOLD'].includes(job.status) ? 'alert' : 'status';
      const receiveBefore = rendererNs(), receivedMs = ms(), receiveAfter = rendererNs();
      current = {job: job.job_id, jobVersion: job.version, sampleSecond: job.process_assessment?.second, processStatus, expectedRole,
        requestId: response.headers.get('x-fixture-request-id'), receivedMs,
        receivedRendererNs: [receiveBefore, receiveAfter]};
    }
    return response;
  };
  new MutationObserver(() => requestAnimationFrame(() => requestAnimationFrame(sample))).observe(document.getElementById('root'),
    {childList:true,subtree:true,characterData:true});
  const frame = () => {
    const root = document.getElementById('root');
    const target = window.fixtureSample;
    if (document.visibilityState === 'visible' && root && current && Number.isInteger(target)
        && current.sampleSecond < target && !observations[target]
        && !root.innerText.includes('마지막 처리 표본 '+target+'초')) { lastAbsent = ms(); lastAbsentRendererNs = rendererNs(); }
    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
  window.observeFixture = {ms, rendererNs, documentEpoch, observations, stale: second => !document.getElementById('root').innerText.includes('마지막 처리 표본 '+second+'초')};
})();
