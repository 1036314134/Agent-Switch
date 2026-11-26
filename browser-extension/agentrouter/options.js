'use strict';

(async () => {
  const protocol = globalThis.AgentRouterBridgeProtocol;
  const input = document.getElementById('service-port');
  const status = document.getElementById('option-status');
  try {
    const settings = await chrome.storage.local.get({ servicePort: protocol.DEFAULT_PORT });
    input.value = protocol.servicePort(settings.servicePort) ?? protocol.DEFAULT_PORT;
  } catch { status.textContent = '无法读取设置，请确认组件已启用后重试。'; }
  document.getElementById('port-form').addEventListener('submit', async event => {
    event.preventDefault();
    const port = protocol.servicePort(input.value);
    if (port === null) {
      status.textContent = '请输入 1 到 65535 之间的有效端口；连接页面需要显式端口，不能使用默认 HTTP 端口 80。';
      return;
    }
    try {
      await chrome.storage.local.set({ servicePort: port });
      status.textContent = '本机端口已保存。请回 Agent Switch 重新点击「连接已有 Chrome」。';
    } catch { status.textContent = '设置尚未保存，请确认组件已启用后重试。'; }
  });
})();
