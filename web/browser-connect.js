'use strict';
(() => {
  const params = new URLSearchParams(location.search);
  const provider = ({github: 'GitHub', linuxdo: 'Linux DO'})[params.get('provider')];
  const valid = provider && /^[a-f0-9]{32}$/.test(params.get('id') || '') && /^[A-Za-z0-9_-]{43}$/.test(location.hash.slice(1));
  document.getElementById('bridge-account').textContent = provider ? 'AgentRouter · ' + provider : 'AgentRouter 账号';
  if (provider === 'Linux DO' && params.get('mode') === 'profile') {
    document.querySelector('h1').textContent = '在当前 Chrome 登录 AgentRouter';
    document.getElementById('bridge-instructions').textContent = '官网已登录时，请在此页核对账号并确认绑定。需要登录时，在官网选择「使用 Linux DO 继续」。请保留官网标签页，直到 Agent Switch 卡片显示「Chrome 账号已绑定」。';
    document.getElementById('bridge-note').textContent = '登录会话保存在这个 Chrome 配置中。组件只将核对过的 AgentRouter 账号 ID 和用户名交给本机。连接有效期为 15 分钟。';
    const status = document.getElementById('bridge-status');
    if (!status.dataset.state) status.textContent = '正在等待 Chrome 连接组件打开官网。如果没有打开，请在扩展程序页面重新加载已更新的 Agent Switch 组件。';
  }
  if (!valid && !document.getElementById('bridge-status').dataset.state) document.getElementById('bridge-status').textContent = '这个连接页面已失效。请回到 Agent Switch，从账号卡片重新连接。';
})();
