"""Check the Windows helper's page and action checks without opening Chrome."""
import base64
import os
from pathlib import Path
import subprocess
import unittest


@unittest.skipUnless(os.name == 'nt', 'Windows PowerShell and UI Automation required')
class ChatFlowsChromeHelperTests(unittest.TestCase):
    def test_recognizes_only_the_official_frame_and_an_actionable_claim(self):
        root = Path(__file__).resolve().parent.parent
        command = r"""
. .\agent_switch\chatflows_chrome.ps1
foreach ($caption in '立即签到','领取今日奖励','签到领取') {
    if (!(Test-ClaimCaption $caption)) { throw 'claim action missing' }
}
foreach ($caption in '登录签到','签到中','已领取，等待下次 12:00','领取失败','查看签到记录','取消领取','') {
    if (Test-ClaimCaption $caption) { throw 'wrong action accepted' }
}
if ((Get-Amount '$1,000.50') -ne 1000.5 -or (Get-Amount '0') -ne 0 -or $null -ne (Get-Amount '领取 50')) {
    throw 'invalid numeric balance'
}
function Find-Document($root, $title) { if ($root.name -ceq $title) { return $root } }
function Get-DocumentUrl($doc) { return $doc.link }
$frame = @{ name = '每日签到 · ChatflowsAI'; link = '' }
foreach ($path in '/checkin/', '/checkin/?sample=fixture') {
    $frame.link = $SiteOrigin + $path
    if (!(Get-SignInFrame $frame)) { throw 'official frame missing' }
}
foreach ($link in 'https://ai.chatflowsai.com.example.org/checkin/', 'https://ai.chatflowsai.com/checkin/history', 'http://ai.chatflowsai.com/checkin/') {
    $frame.link = $link
    if (Get-SignInFrame $frame) { throw 'unrelated frame accepted' }
}
$frame.link = $SiteOrigin + '/checkin/'
$frame.name = 'unrelated'
if (Get-SignInFrame $frame) { throw 'wrong frame title' }
$url = $SiteOrigin + '/custom/daily-checkin#agent-switch-fixture'
$outer = @{name = '每日签到 - ChatflowsAI'; link = $url}
if (!(Get-OwnedDocument $outer $url)) { throw 'missing marked document' }
$outer.link = $SiteOrigin + '/custom/daily-checkin#another-window'
if (Get-OwnedDocument $outer $url) { throw 'another window accepted' }
$Format = 'check_in'
$SiteOrigin = 'https://gogo.aiqingxiang.xyz'
$url = $SiteOrigin + '/check-in#agent-switch-fixture'
$outer = @{name = '签到'; link = $url}
function Find-Document($root, $title) { if (!$title) { return $root } }
if (!(Get-OwnedDocument $outer $url) -or !(Get-SignInFrame $outer)) { throw 'daily page missing' }
foreach ($caption in '立即签到','Check in now') {
    if (!(Test-ClaimCaption $caption)) { throw 'daily claim action missing' }
}
foreach ($caption in '补签','今日已签到','领取今日奖励','付费签到','补签 · 立即签到','签到中') {
    if (Test-ClaimCaption $caption) { throw 'wrong daily action accepted' }
}
"""
        encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-EncodedCommand', encoded],
                       check=True, cwd=root, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
