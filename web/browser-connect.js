'use strict';
(() => {
  const params = new URLSearchParams(location.search);
  const provider = ({github: 'GitHub', linuxdo: 'Linux DO'})[params.get('provider')];
  const valid = provider && /^[a-f0-9]{32}$/.test(params.get('id') || '') && /^[A-Za-z0-9_-]{43}$/.test(location.hash.slice(1));
  document.getElementById('bridge-account').textContent = provider ? 'AgentRouter · ' + provider : 'AgentRouter 账号';
  if (!valid) document.getElementById('bridge-status').textContent = '这个连接页面已失效。请回到 Agent Switch，重新点击「连接已有 Chrome」。';
})();
