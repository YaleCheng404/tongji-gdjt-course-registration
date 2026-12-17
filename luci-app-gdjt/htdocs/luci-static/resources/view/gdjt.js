'use strict';
'require view';
'require form';
'require poll';
'require rpc';
'require ui';

var callStatus = rpc.declare({ object: 'gdjt', method: 'status', reject: true });
var callLectures = rpc.declare({ object: 'gdjt', method: 'lectures', expect: { lectures: [] }, reject: true });
var callRecords = rpc.declare({ object: 'gdjt', method: 'records', expect: { records: [] }, reject: true });
var callLogs = rpc.declare({ object: 'gdjt', method: 'logs', expect: { text: '' }, reject: true });
var callCheckSession = rpc.declare({ object: 'gdjt', method: 'check_session', reject: true });
var callScanNow = rpc.declare({ object: 'gdjt', method: 'scan_now', reject: true });
var callImportSession = rpc.declare({
    object: 'gdjt',
    method: 'import_session',
    params: ['payload'],
    reject: true
});

var AUTH_LABELS = {
    unknown: '未检测',
    missing: '未导入会话（需微信首次授权）',
    valid: '有效',
    expired: '已失效（需微信重新授权）',
    identity_mismatch: '身份不匹配（已暂停）',
    waiting_retry: '等待重试',
    needs_verification: '需要人工微信验证'
};

var NETWORK_LABELS = {
    unknown: '未检测',
    online: '校园网连通正常',
    offline: '校园网断开或 DNS 异常（已保留原会话）'
};

var STATE_LABELS = {
    won: '已报名',
    queued: '等待开放',
    retry: '等待开放/重试',
    cooldown: '冷却等待',
    inflight: '正在抢课',
    full: '已满/已结束',
    ineligible: '资格不足',
    uncertain: '待确认',
    excluded: '已排除',
    needs_verification: '需微信验证'
};

var REASON_LABELS = {
    already_registered: '已在学校端报名',
    school_confirmed: '学校端已确认报名成功',
    school_confirmed_after_reconcile: '重启对账确认成功',
    school_denied_qualification: '无报名资格/未达要求',
    school_denied_submission: '提交被学校拒绝',
    capacity_full: '名额已满',
    full_or_ended: '已满或已结束',
    campus_not_selected: '非所选校区',
    level_not_selected: '非所选级别',
    campus_temporarily_unavailable: '校区信息暂缺，等待复检',
    credential_not_ready: '尚未到领码或开放时间',
    opening_changed: '开放时间变化，重新排队',
    school_cooldown: '触发学校冷却限制',
    confirmation_pending: '等待学校确认结果',
    submission_network_unknown: '提交时网络超时，等待对账',
    confirmation_unavailable: '确认时网络超时，等待对账',
    restart_reconcile: '重启后等待学校端对账',
    session_expired: '会话失效',
    worker_started: '准备抢课中'
};

function fmtEpoch(epoch) {
    if (!epoch || epoch <= 0)
        return '—';
    return new Date(epoch * 1000).toLocaleString();
}

function fmtIso(iso) {
    if (!iso)
        return '—';
    var normalized = String(iso).replace(/(\.\d{3})\d+/, '$1');
    var parsed = Date.parse(normalized);
    if (!isNaN(parsed))
        return new Date(parsed).toLocaleString();
    return String(iso);
}

function stateBadge(state) {
    var label = STATE_LABELS[state] || state || '—';
    var bg = '#e5e7eb';
    var fg = '#1f2937';
    if (state === 'won') {
        bg = '#dcfce7';
        fg = '#166534';
    } else if (state === 'queued' || state === 'retry' || state === 'cooldown' || state === 'inflight') {
        bg = '#dbeafe';
        fg = '#1e40af';
    } else if (state === 'uncertain' || state === 'needs_verification') {
        bg = '#fef3c7';
        fg = '#92400e';
    } else if (state === 'ineligible') {
        bg = '#fee2e2';
        fg = '#991b1b';
    }
    return E('span', {
        'style': 'display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;background:' + bg + ';color:' + fg
    }, label);
}

function renderRowsTable(rows, emptyText) {
    if (!rows || !rows.length)
        return E('p', { 'style': 'color:#6b7280;margin:8px 0' }, emptyText);

    var tbody = E('tbody', {}, rows.map(function(item) {
        var reason = REASON_LABELS[item.reason] || item.reason || '—';
        return E('tr', { 'class': 'tr' }, [
            E('td', { 'class': 'td' }, item.title || item.id || '—'),
            E('td', { 'class': 'td' }, item.campus || '—'),
            E('td', { 'class': 'td' }, item.level || '—'),
            E('td', { 'class': 'td' }, fmtIso(item.opens_at)),
            E('td', { 'class': 'td' }, stateBadge(item.state)),
            E('td', { 'class': 'td' }, reason)
        ]);
    }));

    return E('table', { 'class': 'table' }, [
        E('thead', {}, E('tr', { 'class': 'tr table-titles' }, [
            E('th', { 'class': 'th' }, '讲座名称'),
            E('th', { 'class': 'th' }, '校区'),
            E('th', { 'class': 'th' }, '级别'),
            E('th', { 'class': 'th' }, '报名开放时间'),
            E('th', { 'class': 'th' }, '状态'),
            E('th', { 'class': 'th' }, '说明')
        ])),
        tbody
    ]);
}

return view.extend({
    render: function() {
        var m = new form.Map('gdjt', '同济高等讲堂', '常驻扫描、自动报名、余位捡漏与结果对账；会话失效时通过 Windows 助手或本地授权文件导入更新。');
        var s = m.section(form.NamedSection, 'main', 'gdjt', '报名设置');
        s.tab('basic', '基础筛选');
        s.tab('advanced', '运行参数');

        var enabled = s.taboption('basic', form.Flag, 'enabled', '启用服务');
        enabled.rmempty = false;

        var mode = s.taboption('basic', form.ListValue, 'mode', '运行模式', '首次安装建议保持「仅观察模式」，确认会话和筛选无误后再切为「自动报名」。');
        mode.value('observe', '仅观察（扫描和检查资格，不提交报名）');
        mode.value('active', '自动报名（到点自动提交并确认结果）');
        mode.default = 'observe';
        mode.rmempty = false;

        var campuses = s.taboption('basic', form.MultiValue, 'campuses', '目标校区');
        campuses.value('嘉定', '嘉定校区');
        campuses.value('四平路', '四平路校区');
        campuses.value('沪西', '沪西校区');
        campuses.value('沪北', '沪北校区');
        campuses.default = '嘉定';
        campuses.rmempty = false;
        campuses.validate = function(sectionId, value) {
            return (Array.isArray(value) ? value.length > 0 : !!value) || '请至少选择一个校区。';
        };

        var levels = s.taboption('basic', form.MultiValue, 'levels', '讲座级别');
        levels.value('院级', '院级讲座');
        levels.value('校级', '校级讲座');
        levels.default = '院级';
        levels.rmempty = false;
        levels.validate = function(sectionId, value) {
            return (Array.isArray(value) ? value.length > 0 : !!value) || '请至少选择一个讲座级别。';
        };

        var studentId = s.taboption('basic', form.Value, 'expected_student_id', '绑定学号（推荐）', '填写学号后，导入新授权文件时若微信登录了其他账号将被直接拒绝，防止覆盖错会话。');
        studentId.optional = true;
        studentId.placeholder = '例如 2512345';

        var scanInterval = s.taboption('advanced', form.Value, 'scan_interval', '扫描间隔（秒）');
        scanInterval.datatype = 'and(uinteger,range(15,3600))';
        scanInterval.default = '60';
        scanInterval.rmempty = false;

        var healthInterval = s.taboption('advanced', form.Value, 'health_interval', '会话体检间隔（秒）');
        healthInterval.datatype = 'and(uinteger,range(60,86400))';
        healthInterval.default = '300';
        healthInterval.rmempty = false;

        var workers = s.taboption('advanced', form.Value, 'workers', '并发工作线程数');
        workers.datatype = 'and(uinteger,range(1,8))';
        workers.default = '4';
        workers.rmempty = false;

        var advanceSec = s.taboption('advanced', form.Value, 'advance_prepare_seconds', '提前驻留准备（秒）');
        advanceSec.datatype = 'and(uinteger,range(30,600))';
        advanceSec.default = '180';
        advanceSec.rmempty = false;

        var cooldownSec = s.taboption('advanced', form.Value, 'cooldown_seconds', '冷却重试间隔（秒）');
        cooldownSec.datatype = 'and(uinteger,range(1,1800))';
        cooldownSec.default = '181';
        cooldownSec.rmempty = false;

        var serviceEl = E('dd');
        var modeEl = E('dd');
        var networkEl = E('dd');
        var authEl = E('dd');
        var studentEl = E('dd');
        var lastScanEl = E('dd');
        var nextBookEl = E('dd');
        var offsetEl = E('dd');

        var loginBanner = E('div', { 'style': 'margin:8px 0;padding:10px 12px;border-radius:6px;display:none' });
        var loginStatusEl = E('dd');
        var lastRenewalEl = E('dd');
        var rotationsEl = E('dd');
        var loginFeedback = E('p', { 'role': 'status', 'aria-live': 'polite' });
        var statusFeedback = E('p', { 'role': 'status', 'aria-live': 'polite' });

        var lecturesContainer = E('div', {}, '加载中…');
        var recordsContainer = E('div', {}, '加载中…');
        var logsPre = E('pre', { 'style': 'max-height:18em;overflow:auto;white-space:pre-wrap;background:#f8fafc;padding:10px;border:1px solid #e2e8f0;border-radius:6px' });

        var recordFilter = E('select', { 'class': 'cbi-input-select', 'style': 'margin-bottom:8px' }, [
            E('option', { 'value': 'all' }, '全部状态'),
            E('option', { 'value': 'won' }, '已报名'),
            E('option', { 'value': 'waiting' }, '等待开放 / 重试'),
            E('option', { 'value': 'full' }, '已满 / 已结束'),
            E('option', { 'value': 'ineligible' }, '资格不足'),
            E('option', { 'value': 'uncertain' }, '待确认'),
            E('option', { 'value': 'excluded' }, '已排除')
        ]);

        var cachedRecords = [];

        var scanBtn = E('button', { 'class': 'cbi-button cbi-button-action', 'type': 'button' }, '立即扫描');
        var refreshBtn = E('button', { 'class': 'cbi-button', 'type': 'button' }, '刷新状态');
        var checkSessionBtn = E('button', { 'class': 'cbi-button cbi-button-action', 'type': 'button' }, '检查会话');
        var refreshLogsBtn = E('button', { 'class': 'cbi-button', 'type': 'button' }, '刷新日志');

        var fileInput = E('input', { 'type': 'file', 'accept': '.json,application/json' });
        var uploadBtn = E('button', { 'class': 'cbi-button cbi-button-apply', 'type': 'button' }, '导入授权文件 (login-candidate.json)');

        function renderRecordList() {
            var val = recordFilter.value;
            var filtered = cachedRecords.filter(function(item) {
                if (val === 'all') return true;
                if (val === 'waiting') return item.state === 'queued' || item.state === 'retry' || item.state === 'cooldown' || item.state === 'inflight';
                return item.state === val;
            });
            recordsContainer.innerHTML = '';
            recordsContainer.appendChild(renderRowsTable(filtered, '当前筛选下暂无报名记录。'));
        }

        recordFilter.addEventListener('change', renderRecordList);

        function updateStatusPanel(st) {
            if (!st) {
                serviceEl.textContent = '无法读取状态';
                return;
            }
            serviceEl.textContent = st.running ? '运行中（线程 ' + (st.workers || 0) + '/' + (st.max_workers || 4) + '）' : (st.enabled ? '已启用，服务未运行' : '已停用');
            modeEl.textContent = st.mode === 'active' ? '自动报名' : '仅观察（不提交）';
            networkEl.textContent = NETWORK_LABELS[st.network] || '未检测';
            var authText = AUTH_LABELS[st.authentication] || st.authentication || '未检测';
            authEl.textContent = authText;
            loginStatusEl.textContent = authText;

            var sidText = st.student_id || '—';
            if (st.student_name)
                sidText += '（' + st.student_name + '）';
            studentEl.textContent = sidText;

            lastScanEl.textContent = st.last_scan_at ? fmtEpoch(st.last_scan_at) + '（发现 ' + (st.discovered || 0) + ' 场）' : '尚未扫描';
            nextBookEl.textContent = st.next_booking_at ? fmtIso(st.next_booking_at) + (st.next_booking_title ? ' · ' + st.next_booking_title : '') : '暂无待抢讲座';
            offsetEl.textContent = typeof st.server_offset === 'number' ? (st.server_offset >= 0 ? '+' : '') + st.server_offset.toFixed(3) + ' 秒' : '—';
            lastRenewalEl.textContent = fmtEpoch(st.last_renewal_at);
            rotationsEl.textContent = String(st.session_rotations || 0) + ' 次';

            if (st.authentication === 'expired' || st.authentication === 'missing' || st.authentication === 'identity_mismatch') {
                loginBanner.style.display = 'block';
                loginBanner.style.background = '#fef2f2';
                loginBanner.style.border = '1px solid #fecaca';
                loginBanner.style.color = '#991b1b';
                loginBanner.textContent = st.authentication === 'missing'
                    ? '尚未导入有效讲堂会话：请在 Windows 运行 GDJT-Renew.exe 完成微信授权同步，或在下方直接上传 login-candidate.json。'
                    : st.authentication === 'identity_mismatch'
                        ? '当前会话学号与设置中的绑定学号不匹配，自动报名已暂停，请重新导入本人授权文件。'
                        : '讲堂登录已失效，路由器已暂停报名。请使用 Windows 续期助手或在下方导入新的 login-candidate.json，校验通过后会自动恢复。';
            } else if (st.authentication === 'valid') {
                loginBanner.style.display = 'block';
                loginBanner.style.background = '#f0fdf4';
                loginBanner.style.border = '1px solid #bbf7d0';
                loginBanner.style.color = '#166534';
                loginBanner.textContent = '登录态有效，路由器正在后台独立维护会话并在学校主动更新时自动保存。';
            } else {
                loginBanner.style.display = 'none';
            }

            scanBtn.disabled = m.readonly || !st.enabled || !st.running;
        }

        async function refreshAll() {
            var st = await callStatus().catch(function() { return null; });
            updateStatusPanel(st);

            var lecData = await callLectures().catch(function() { return []; });
            lecturesContainer.innerHTML = '';
            lecturesContainer.appendChild(renderRowsTable(lecData, '暂无发现的讲座记录。'));

            var recData = await callRecords().catch(function() { return []; });
            cachedRecords = Array.isArray(recData) ? recData : [];
            renderRecordList();
        }

        async function refreshLogs() {
            var data = await callLogs().catch(function() { return null; });
            logsPre.textContent = data === null ? '无法读取运行日志。' : (data || '暂无运行日志。');
        }

        scanBtn.addEventListener('click', async function() {
            scanBtn.disabled = true;
            try {
                var res = await callScanNow();
                statusFeedback.textContent = (res && res.message) || '已提交扫描请求。';
                await refreshAll();
            } catch (err) {
                statusFeedback.textContent = '触发扫描失败：' + (err && err.message ? err.message : String(err));
            } finally {
                scanBtn.disabled = false;
            }
        });

        refreshBtn.addEventListener('click', function() {
            return Promise.all([refreshAll(), refreshLogs()]);
        });

        refreshLogsBtn.addEventListener('click', refreshLogs);

        checkSessionBtn.addEventListener('click', async function() {
            checkSessionBtn.disabled = true;
            loginFeedback.textContent = '正在向同济高等讲堂接口校验会话与校园网连通性…';
            try {
                var res = await callCheckSession();
                loginFeedback.textContent = (res && res.message) || '检查完成。';
                await refreshAll();
            } catch (err) {
                loginFeedback.textContent = '会话检查失败：' + (err && err.message ? err.message : String(err));
            } finally {
                checkSessionBtn.disabled = false;
            }
        });

        uploadBtn.addEventListener('click', function() {
            var file = fileInput.files && fileInput.files[0];
            if (!file) {
                loginFeedback.textContent = '请先选择 login-candidate.json 文件。';
                return;
            }
            if (file.size > 65536) {
                loginFeedback.textContent = '文件过大（超过 64 KB），请确认选择的是正确的 login-candidate.json。';
                return;
            }
            uploadBtn.disabled = true;
            loginFeedback.textContent = '正在验证学生身份与讲堂业务接口…';
            var reader = new FileReader();
            reader.onload = async function() {
                try {
                    var parsed = JSON.parse(String(reader.result || '{}'));
                    var res = await callImportSession(parsed);
                    if (res && res.ok) {
                        loginFeedback.textContent = '导入并验证成功！学号：' + (res.student_id || '已确认') + '，旧会话已备份并自动恢复服务。';
                        fileInput.value = '';
                        await refreshAll();
                        await refreshLogs();
                    } else {
                        loginFeedback.textContent = '导入被拒绝（原会话已保留）：' + ((res && res.message) || '校验未通过');
                    }
                } catch (err) {
                    loginFeedback.textContent = '授权文件解析或导入失败（原会话已保留）：' + (err && err.message ? err.message : String(err));
                } finally {
                    uploadBtn.disabled = false;
                }
            };
            reader.onerror = function() {
                loginFeedback.textContent = '读取本地文件失败。';
                uploadBtn.disabled = false;
            };
            reader.readAsText(file, 'utf-8');
        });

        return Promise.all([m.render(), refreshAll(), refreshLogs()]).then(function(results) {
            var formNode = results[0];
            poll.add(refreshAll, 5);
            return E('div', {}, [
                E('div', { 'class': 'cbi-section' }, [
                    E('h3', {}, '运行状态'),
                    E('dl', {}, [
                        E('dt', {}, '服务状态'), serviceEl,
                        E('dt', {}, '当前模式'), modeEl,
                        E('dt', {}, '校园网连通性'), networkEl,
                        E('dt', {}, '登录状态'), authEl,
                        E('dt', {}, '已验证学号'), studentEl,
                        E('dt', {}, '上次扫描时间'), lastScanEl,
                        E('dt', {}, '下次报名时间'), nextBookEl,
                        E('dt', {}, '服务器时钟偏差'), offsetEl
                    ]),
                    E('div', {}, [scanBtn, ' ', refreshBtn]),
                    statusFeedback
                ]),
                formNode,
                E('div', { 'class': 'cbi-section' }, [
                    E('h3', {}, '登录管理'),
                    loginBanner,
                    E('dl', {}, [
                        E('dt', {}, '当前会话'), loginStatusEl,
                        E('dt', {}, '最近续期时间'), lastRenewalEl,
                        E('dt', {}, '服务端自动刷新次数'), rotationsEl
                    ]),
                    E('div', { 'style': 'margin:8px 0' }, [checkSessionBtn]),
                    E('div', { 'style': 'margin:8px 0;display:flex;gap:8px;align-items:center;flex-wrap:wrap' }, [
                        fileInput,
                        uploadBtn
                    ]),
                    E('p', { 'style': 'color:#6b7280;font-size:12px' }, '安全说明：日志与 LuCI 接口永不回显任何 Cookie 值，且新授权文件校验失败时自动保留原有会话。'),
                    loginFeedback
                ]),
                E('div', { 'class': 'cbi-section' }, [
                    E('h3', {}, '讲座列表'),
                    lecturesContainer
                ]),
                E('div', { 'class': 'cbi-section' }, [
                    E('h3', {}, '报名记录'),
                    recordFilter,
                    recordsContainer
                ]),
                E('div', { 'class': 'cbi-section' }, [
                    E('h3', {}, '运行日志'),
                    E('div', { 'style': 'margin-bottom:8px' }, [refreshLogsBtn]),
                    logsPre
                ])
            ]);
        });
    }
});
