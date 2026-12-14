using namespace System.Windows.Automation
param(
    [ValidateSet('balance', 'checkin')][string]$Mode = 'checkin',
    [ValidateSet('chatflows', 'check_in')][string]$Format = 'chatflows',
    [ValidatePattern('^https://[a-zA-Z0-9.-]+(:[0-9]+)?$')][string]$SiteOrigin = 'https://ai.chatflowsai.com',
    [ValidatePattern('^/[a-zA-Z0-9_-][a-zA-Z0-9_./-]{0,240}$')][string]$PagePath = '/custom/daily-checkin'
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

function New-Result($status, $code, $message) {
    return @{ status = $status; code = $code; message = $message }
}

function Get-ChromeExecutable {
    foreach ($dir in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if (!$dir) { continue }
        $file = Join-Path $dir 'Google\Chrome\Application\chrome.exe'
        if ([IO.File]::Exists($file)) { return $file }
    }
}

function Get-ChromeWindows {
    $class = [PropertyCondition]::new([AutomationElement]::ClassNameProperty, 'Chrome_WidgetWin_1')
    return [AutomationElement]::RootElement.FindAll([TreeScope]::Children, $class)
}

function Get-DocumentUrl($document) {
    $value = $null
    if ($document.TryGetCurrentPattern([ValuePattern]::Pattern, [ref]$value)) {
        return $value.Current.Value
    }
}

function Find-Document($root, $title) {
    $doc = [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, [ControlType]::Document)
    if (!$title) { return $root.FindFirst([TreeScope]::Descendants, $doc) }
    $name = [PropertyCondition]::new([AutomationElement]::NameProperty, $title)
    return $root.FindFirst([TreeScope]::Descendants, [AndCondition]::new($doc, $name))
}

function Get-OwnedDocument($window, $url) {
    $title = if ($SiteOrigin -ceq 'https://ai.chatflowsai.com' -and $Format -eq 'chatflows') { '每日签到 - ChatflowsAI' }
    $doc = Find-Document $window $title
    if ($doc -and (Get-DocumentUrl $doc) -ceq $url) { return $doc }
}

function Get-SignInFrame($document) {
    if ($Format -eq 'check_in') { return $document }
    $title = if ($SiteOrigin -ceq 'https://ai.chatflowsai.com') { '每日签到 · ChatflowsAI' }
    $frame = Find-Document $document $title
    if (!$frame) { return }
    # The page sometimes puts a session value in the query. Check only the address before it.
    $raw = Get-DocumentUrl $frame
    if ($raw -and $raw.Split([char[]]'?#', 2)[0] -ceq ($SiteOrigin + '/checkin/')) { return $frame }
}

function Get-Amount([string]$label) {
    if ($label -notmatch '^\s*[＄$￥¥]?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*(?:USD|美元|站内额度)?\s*$') { return }
    $amount = 0.0
    if ([double]::TryParse($Matches[1], [Globalization.NumberStyles]::Number,
            [Globalization.CultureInfo]::InvariantCulture, [ref]$amount) -and ![double]::IsInfinity($amount)) {
        return $amount
    }
}

function Read-Frame($frame) {
    $id = [PropertyCondition]::new([AutomationElement]::AutomationIdProperty, 'btn')
    $type = [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, [ControlType]::Button)
    $buttons = $frame.FindAll([TreeScope]::Descendants, [AndCondition]::new($id, $type))
    if ($buttons.Count -ne 1) { return }
    $button = $buttons[0]
    $texts = $frame.FindAll([TreeScope]::Descendants,
        [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, [ControlType]::Text))
    $signed = $false
    $date = $false
    $balance = $null
    $reward = $null
    $field = ''
    foreach ($node in $texts) {
        $label = $node.Current.Name.Trim()
        if ($label -ceq '本轮已签到') { $signed = $true }
        if ($label -match '^签到时间[：:]\s*\d{4}[-/]\d{1,2}[-/]\d{1,2}\b') { $date = $true }
        if ($field -eq 'balance') { $balance = Get-Amount $label }
        if ($field -eq 'reward') { $reward = Get-Amount $label }
        if ($label -match '^签到成功[，,！! ]+\s*(?:获得|领取)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:额度|积分)[！!。.]?$') {
            $reward = Get-Amount $Matches[1]
        }
        $field = ''
        if ($label -ceq '当前余额') { $field = 'balance' }
        if ($label -match '^(?:本次奖励|本轮奖励|本次领取)$') { $field = 'reward' }
    }
    $caption = $button.Current.Name.Trim()
    $enabled = $button.Current.IsEnabled
    return @{
        button = $button; balance = $balance; reward = $reward
        signed = (!$enabled -and $caption -match '^已领取[，, ]*等待下次\s*\d{1,2}:\d{2}$' -and ($signed -or $date))
        ready = ($enabled -and !$button.Current.IsOffscreen -and (Test-ClaimCaption $caption))
    }
}

function Test-ClaimCaption([string]$caption) {
    if ($Format -eq 'check_in') { return $caption.Trim() -match '^(立即签到|Check in now)$' }
    return $caption.Length -le 32 -and $caption -match '签到|领取' -and
        $caption -notmatch '已|等待|加载|登录|暂|重试|下次|失败|记录|详情|规则|退出|取消|中|不可|未|不能|明日|明天|查看|帮助|删除|清空|模拟|补签|付费|扣除'
}

function Read-DailyPage($document) {
    # A daily reward is distinct from paid makeup actions on the same calendar.
    $buttons = $document.FindAll([TreeScope]::Descendants,
        [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, [ControlType]::Button))
    $button = $null
    foreach ($candidate in $buttons) {
        $caption = $candidate.Current.Name.Trim()
        if (!(Test-ClaimCaption $caption) -and $caption -notmatch '^(今日已签到|Checked in today)$') { continue }
        if ($button) { return }
        $button = $candidate
    }
    if (!$button) { return }
    $texts = $document.FindAll([TreeScope]::Descendants,
        [PropertyCondition]::new([AutomationElement]::ControlTypeProperty, [ControlType]::Text))
    $earned = $false
    $available = $false
    $reward = $null
    $balance = $null
    $field = ''
    foreach ($text in $texts) {
        $label = $text.Current.Name.Trim()
        if ($label -match '^(签到功能暂未开启|Check-in is currently disabled)$') { return }
        if ($field -eq 'balance') { $balance = Get-Amount $label }
        if ($field -eq 'reward') { $reward = Get-Amount $label }
        $field = ''
        if ($label -match '^(当前余额|Balance|Current balance)$') { $field = 'balance' }
        if ($label -match '^(今日已获得|Earned today)$') { $field = 'reward'; $earned = $true }
        if ($label -match '^(今日签到可得|Today''s reward)$') { $available = $true }
    }
    $caption = $button.Current.Name.Trim()
    $enabled = $button.Current.IsEnabled
    return @{
        button = $button; balance = $balance; reward = $reward
        signed = (!$enabled -and $earned -and !$available -and $caption -match '^(今日已签到|Checked in today)$')
        ready = ($enabled -and $available -and !$earned -and !$button.Current.IsOffscreen -and (Test-ClaimCaption $caption))
    }
}

function Read-ChromeCheckin([string]$action) {
    $chrome = Get-ChromeExecutable
    if (!$chrome) { return New-Result 'error' 'CHROME_MISSING' '未找到本机 Google Chrome。' }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $mutex = [Threading.Mutex]::new($false, "Local\AgentSwitch.DailyCheckin.$sid")
    $locked = $false
    $window = $null
    $clicked = $false
    $url = $SiteOrigin + $PagePath + '#agent-switch-' + [Guid]::NewGuid().ToString('N')
    try {
        try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (!$locked) { return New-Result 'error' 'BUSY' '已有浏览器签到操作正在运行。' }
        $existing = @{}
        foreach ($w in Get-ChromeWindows) { $existing[$w.Current.NativeWindowHandle] = $true }
        Start-Process -FilePath $chrome -ArgumentList "--app=$url" -WindowStyle Hidden
        $watch = [Diagnostics.Stopwatch]::StartNew()
        $sawFrame = $false
        while ($watch.Elapsed.TotalSeconds -lt 70) {
            Start-Sleep -Milliseconds 400
            try {
                if (!$window) {
                    foreach ($candidate in Get-ChromeWindows) {
                        if ($existing.ContainsKey($candidate.Current.NativeWindowHandle)) { continue }
                        $proc = Get-Process -Id $candidate.Current.ProcessId -ErrorAction SilentlyContinue
                        if (!$proc -or $proc.ProcessName -ine 'chrome' -or $proc.Path -ine $chrome) { continue }
                        if (Get-OwnedDocument $candidate $url) { $window = $candidate; break }
                    }
                }
                if (!$window) { continue }
                $document = Get-OwnedDocument $window $url
                if (!$document) { continue }
                $frame = Get-SignInFrame $document
                if (!$frame) { continue }
                $sawFrame = $true
                $state = if ($Format -eq 'check_in') { Read-DailyPage $frame } else { Read-Frame $frame }
                if (!$state) { continue }
                if ($action -eq 'balance') {
                    if ($null -eq $state.balance) { continue }
                    return @{ status = 'ok'; amount = $state.balance; unit = '站内额度'; message = '已读取本站当前余额。' }
                }
                if ($state.signed) {
                    if ($clicked) {
                        $receipt = @{ status = 'success'; message = '官网已确认本轮签到。' }
                        if ($null -ne $state.reward) {
                            $receipt.reward = $state.reward
                            $receipt.reward_unit = '站内额度'
                        }
                        return $receipt
                    }
                    return @{ status = 'already'; message = '官网已确认本轮已签到。' }
                }
                if (!$clicked -and $state.ready) {
                    $invoke = $null
                    if (!$state.button.TryGetCurrentPattern([InvokePattern]::Pattern, [ref]$invoke)) { continue }
                    # Recheck the marked document and the exact action before clicking once.
                    $liveDoc = Get-OwnedDocument $window $url
                    if (!$liveDoc) { continue }
                    $liveFrame = Get-SignInFrame $liveDoc
                    if (!$liveFrame -or ![Automation]::Compare($liveFrame, $frame)) { continue }
                    if ($Format -eq 'check_in') {
                        $liveState = Read-DailyPage $liveFrame
                        if (!$liveState.ready -or ![Automation]::Compare($liveState.button, $state.button)) { continue }
                    }
                    if (!$state.button.Current.IsEnabled -or !(Test-ClaimCaption $state.button.Current.Name)) { continue }
                    $clicked = $true
                    $invoke.Invoke()
                }
            } catch [ElementNotAvailableException] { continue }
        }
        if ($clicked) { return New-Result 'unverified' 'RESULT_UNKNOWN' '已点击签到，官网尚未确认本轮结果。' }
        if ($sawFrame) {
            if ($action -eq 'balance') { return New-Result 'unavailable' 'PAGE_CHANGED' '官网未显示可识别的余额。' }
            return New-Result 'unverified' 'PAGE_CHANGED' '官网未显示可确认的签到状态。'
        }
        return New-Result 'manual_required' 'LOGIN_REQUIRED' '未打开已登录的签到页，请在当前 Chrome 确认本站登录状态。'
    } catch {
        if ($clicked) { return New-Result 'unverified' 'RESULT_UNKNOWN' '已尝试点击签到，请到官网确认本轮结果。' }
        return New-Result 'error' 'PAGE_CHANGED' '未能在当前 Chrome 核对签到页。'
    } finally {
        if ($window) {
            try {
                if (Get-OwnedDocument $window $url) {
                    $pattern = $null
                    if ($window.TryGetCurrentPattern([WindowPattern]::Pattern, [ref]$pattern)) { $pattern.Close() }
                }
            } catch {}
        }
        if ($locked) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    try { $result = Read-ChromeCheckin $Mode }
    catch { $result = New-Result 'error' 'PAGE_CHANGED' '无法启动浏览器签到。' }
    [Console]::WriteLine((ConvertTo-Json -InputObject $result -Compress))
}
