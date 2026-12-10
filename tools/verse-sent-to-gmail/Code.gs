/**
 * Verse 寄件備份 -> Gmail（Apps Script）
 * 讀取自己的 HCL Verse 寄件備份，轉成 EML（含附件）匯入自己的 Gmail。對 Verse 唯讀：不搬信、不寄信。
 * 登入與讀信方式移植自 tools/hcl-verse-client。完整說明見同目錄 README.md。
 *
 * 指令碼屬性（專案設定 > 指令碼屬性，自行新增，切勿寫進程式碼）：
 *   VERSE_BASE    （選填）Verse 網址（https://…）；預設 https://mail1.ecic.com.tw
 *   HCL_USERNAME  你自己的 Verse 帳號
 *   HCL_PASSWORD  你自己的 Verse 密碼
 *   MAIL_DOMAIN   （選填）帳號沒有 @ 時自動補上的網域；預設 ecic.com.tw
 *   NOTIFY_TO     （選填）失敗通知收件信箱
 * 日常使用：runImport（手動跑一批）、installTrigger（每小時自動）、removeTriggers（停止）。
 * 去重：已上傳的 UNID 記在指令碼屬性 DONE_n；resetImported 會清掉（慎用，會重複匯入）。
 * 基本檢查：step1_testLogin、step2_listFolder（會把信件主旨印在執行記錄，注意別外流）。
 */
var BASE = '';  // 由 baseUrl_() 決定（指令碼屬性 VERSE_BASE，預設見 DEFAULT_VERSE_BASE；login_ 開頭載入）
var SRC_FOLDER = '($Sent)';   // Verse 的寄件備份是 ($Sent) 檢視；(Sent) 資料夾是空的，不要用
var LIMIT = 5;                 // 僅 step2 診斷列出幾封；匯入不受此限
var BUDGET_MS = 270000;        // 每次執行的時間預算（Apps Script 上限 6 分鐘）
var GMAIL_LABEL = 'Notes_Import';        // 沿用既有標籤

// ---------- HTTP + 手動 cookie jar ----------
var JAR = {};
var TRAIL = []; // 轉址過程出現過的網址/Location
function fetchJ_(url, opt, hops) {
  hops = hops || 0;
  opt = opt || {};
  opt.followRedirects = false;
  opt.muteHttpExceptions = true;
  opt.headers = opt.headers || {};
  opt.headers['User-Agent'] = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
  var ck = Object.keys(JAR).map(function (k) { return k + '=' + JAR[k]; }).join('; ');
  if (ck) opt.headers['Cookie'] = ck;
  var r = UrlFetchApp.fetch(url, opt);
  var sc = r.getAllHeaders()['Set-Cookie'];
  if (sc) {
    var list = Array.isArray(sc) ? sc : sc.split(/,(?=\s*[A-Za-z0-9_.-]+=)/);
    list.forEach(function (c) {
      var nv = c.split(';')[0], i = nv.indexOf('=');
      if (i > 0) JAR[nv.slice(0, i).trim()] = nv.slice(i + 1).trim();
    });
  }
  var code = r.getResponseCode();
  TRAIL.push(url);
  var _loc = r.getAllHeaders()['Location'] || r.getAllHeaders()['location'];
  if (_loc) TRAIL.push(String(_loc));
  if (code >= 300 && code < 400 && hops < 8) {
    var loc = r.getAllHeaders()['Location'] || r.getAllHeaders()['location'];
    if (loc) {
      if (loc.indexOf('http') !== 0) loc = BASE + (loc.charAt(0) === '/' ? '' : '/') + loc;
      return fetchJ_(loc, { method: 'get' }, hops + 1);
    }
  }
  return r;
}

function creds_() {
  var p = PropertiesService.getScriptProperties();
  var u = p.getProperty('HCL_USERNAME'), pw = p.getProperty('HCL_PASSWORD');
  if (!u || !pw) throw new Error('請先在「專案設定 > 指令碼屬性」設定 HCL_USERNAME / HCL_PASSWORD');
  return { u: u.trim(), p: pw.replace(/[\r\n]/g, '') };
}

var DEFAULT_VERSE_BASE = 'https://mail1.ecic.com.tw';
function baseUrl_() {
  var b = (PropertiesService.getScriptProperties().getProperty('VERSE_BASE') || '').trim() || DEFAULT_VERSE_BASE;
  if (!/^https:\/\//i.test(b)) throw new Error('VERSE_BASE 必須以 https:// 開頭');
  return b.replace(/\/+$/, '');
}
var DEFAULT_MAIL_DOMAIN = 'ecic.com.tw';
function mailDomain_() {
  return (PropertiesService.getScriptProperties().getProperty('MAIL_DOMAIN') || '').trim() || DEFAULT_MAIL_DOMAIN;
}

function login_() {
  BASE = baseUrl_();
  JAR = {};
  var c = creds_();
  var users = [c.u];
  if (c.u.indexOf('@') < 0 && mailDomain_()) users.push(c.u + '@' + mailDomain_());
  for (var i = 0; i < users.length; i++) {
    fetchJ_(BASE + '/names.nsf?Login', {
      method: 'post',
      payload: { Username: users[i], Password: c.p, RedirectTo: '/api' },
      headers: { Origin: BASE, Referer: BASE + '/verse' }
    });
    if (JAR['LtpaToken'] || JAR['DomAuthSessId']) {
      var mail = discoverMail_();
      if (!mail) throw new Error('登入成功但找不到 mailfile，停止以免讀錯信箱');
      return mail;
    }
  }
  throw new Error('登入失敗：沒拿到 LtpaToken / DomAuthSessId（cookie 名單：' + Object.keys(JAR).join(',') + '）');
}

function discoverMail_() {
  var re = /\/mail\/[A-Za-z0-9_.-]+\.nsf/i;
  var paths = ['/verse/userinfo?sq=1&xhr=1', '/verse', '/api'];
  for (var i = 0; i < paths.length; i++) {
    TRAIL = [];
    var r = fetchJ_(BASE + paths[i], { method: 'get' });
    var m = (TRAIL.join('\n') + '\n' + r.getContentText().slice(0, 300000)).match(re);
    if (m) return m[0];
  }
  return null;
}

function getJson_(mail, path) {
  var r = fetchJ_(BASE + path, { method: 'get', headers: { Accept: 'application/json' } });
  if (r.getResponseCode() !== 200) throw new Error('HTTP ' + r.getResponseCode() + ' ' + path);
  return JSON.parse(r.getContentText());
}

// ---------- 資料夾 / 信件清單 ----------
function scalar_(v) {
  if (v && typeof v === 'object' && !Array.isArray(v)) {
    if ('data' in v) return scalar_(v.data);
  }
  if (Array.isArray(v)) return v.length ? scalar_(v[0]) : '';
  return v == null ? '' : v;
}

function findFolder_(mail, name) {
  var data = getJson_(mail, mail + '/api/data/collections?ps=100&page=0');
  var arr = Array.isArray(data) ? data : (data['@entries'] || data.entries || []);
  for (var i = 0; i < arr.length; i++) {
    var e = arr[i], f = e['@folder'];
    if (!(f === true || String(f).toLowerCase() === 'true')) continue;
    var t = String(scalar_(e['@title'] || e.title));
    var tail = t.split(/[>\/\\]/).pop();
    if (t === name || tail === name)
      return { title: t, unid: String(scalar_(e['@unid'] || e.unid)) };
  }
  return null;
}

function resolveSrc_(mail, name) {
  // ($Sent)、($Inbox) 這類是檢視，直接當 view 名稱使用；其餘走資料夾查詢
  if (name.indexOf('($') === 0) return { title: name, unid: name };
  return findFolder_(mail, name);
}

function listUnids_(mail, folderUnid, count) {
  var d = getJson_(mail, mail + '/' + encodeURIComponent(folderUnid).replace(/%24/g, '$') + '?ReadViewEntries&outputformat=JSON&count=' + count + '&start=1');
  var ve = d.viewentry || [];
  if (!Array.isArray(ve)) ve = [ve];
  return { total: d['@toplevelentries'], unids: ve.map(function (e) { return e['@unid']; }).filter(String) };
}

// ---------- 讀信 ----------
function getDoc_(mail, unid) {
  return getJson_(mail, mail + '/api/data/documents/unid/' + unid);
}

// ---------- 組 EML（保留原始 transfer-encoding，避免自己解碼）----------
function b64_(s) { return Utilities.base64Encode(Utilities.newBlob(s).getBytes()); }
function wrap_(s) { return s.replace(/(.{76})/g, '$1\r\n'); }
function hdr_(s) { return /^[\x20-\x7e]*$/.test(s) ? s : '=?UTF-8?B?' + b64_(s) + '?='; }

// Domino 資料服務把 Body 給成「攤平的 MIME 段落清單」，每段用 boundary 屬性指向父層 multipart。
// 這裡依該關係重建巢狀結構，並保留原本的 Content-Type / 傳輸編碼 / 附件檔名，不重新解碼。
function boundaryOf_(ct) {
  var m = String(ct).match(/boundary\s*=\s*"?([^";]+)"?/i);
  return m ? m[1] : null;
}
function bodyParts_(body) {
  var parts = body && (body.content || (body.data !== undefined ? [body] : null));
  return Array.isArray(parts) ? parts : [];
}
function buildTree_(parts) {
  var nodes = parts.map(function (p) {
    var isMulti = /^multipart\//i.test(String(p.contentType || ''));
    return { p: p, multi: isMulti, B: isMulti ? boundaryOf_(p.contentType) : null, kids: [] };
  });
  var byB = {};
  nodes.forEach(function (n) { if (n.B) byB['--' + n.B] = n; });
  var roots = [];
  nodes.forEach(function (n) {
    var par = n.p.boundary && byB[n.p.boundary];
    if (par && par !== n) par.kids.push(n); else roots.push(n);
  });
  if (roots.length === 1) return roots[0];
  // 找不到單一根節點時，包一層 multipart/mixed
  var B = 'verse_root_' + Utilities.getUuid().replace(/-/g, '');
  return { p: { contentType: 'multipart/mixed; boundary="' + B + '"' }, multi: true, B: B, kids: roots };
}
// 把節點寫成「標頭 + 空行 + 本體」的行；標頭行可由呼叫端先放進 lines
function emitNode_(n, lines) {
  var p = n.p;
  lines.push('Content-Type: ' + String(p.contentType || 'application/octet-stream'));
  if (n.multi) {
    if (!n.B) { lines.pop(); n.B = 'verse_' + Utilities.getUuid().replace(/-/g, ''); lines.push('Content-Type: ' + String(p.contentType).replace(/;.*$/, '') + '; boundary="' + n.B + '"'); }
    lines.push('');
    n.kids.forEach(function (k) { lines.push('--' + n.B); emitNode_(k, lines); });
    lines.push('--' + n.B + '--');
    return;
  }
  var enc = String(p.contentTransferEncoding || '').toLowerCase();
  var data = String(p.data == null ? '' : p.data);
  if (enc === 'base64' || enc === 'quoted-printable') {
    lines.push('Content-Transfer-Encoding: ' + enc);
    if (p.contentDisposition) lines.push('Content-Disposition: ' + p.contentDisposition);
    if (p.contentID) lines.push('Content-ID: ' + p.contentID);
    lines.push('');
    lines.push(enc === 'base64' && data.indexOf('\n') < 0 ? wrap_(data) : data);
  } else {
    // 沒標示編碼的文字：改以 UTF-8 base64 送出
    lines[lines.length - 1] = 'Content-Type: ' + String(p.contentType || 'text/plain').split(';')[0] + '; charset=UTF-8';
    lines.push('Content-Transfer-Encoding: base64');
    if (p.contentDisposition) lines.push('Content-Disposition: ' + p.contentDisposition);
    if (p.contentID) lines.push('Content-ID: ' + p.contentID);
    lines.push('');
    lines.push(wrap_(b64_(data)));
  }
}

// ---------- 位址處理（Notes 辨識名稱 -> RFC 5322）----------
function selfEmail_() {
  var u = creds_().u;
  return u.indexOf('@') >= 0 ? u : u + '@' + (mailDomain_() || 'unknown.invalid');
}
function cnName_(s) {
  var m = String(s).match(/CN=([^\/]+)/i);
  return m ? m[1].trim() : '';
}
function slug_(n) { return n.toLowerCase().replace(/[^a-z0-9]+/g, '.').replace(/^\.+|\.+$/g, '') || 'unknown'; }
function dispName_(n) { return /^[\x20-\x7e]*$/.test(n) ? '"' + n.replace(/"/g, '') + '"' : hdr_(n); }
function fmtOne_(s) {
  s = String(s).trim();
  if (!s) return '';
  if (/^CN=/i.test(s)) { var n = cnName_(s); return dispName_(n) + ' <' + slug_(n) + '@notes.invalid>'; }
  if (/@/.test(s)) return s;
  return dispName_(s) + ' <' + slug_(s) + '@notes.invalid>';
}
function fmtList_(v) {
  if (v == null || v === '') return '';
  var arr = Array.isArray(v) ? v : String(v).split(/\s*[;,]\s*(?=CN=|[^,;]*@)/);
  return arr.map(function (x) { return fmtOne_(scalar_(x)); }).filter(String).join(', ');
}
function fmtFrom_(raw, isSent) {
  if (/@/.test(raw) && !/^CN=/i.test(raw)) return raw;
  var n = cnName_(raw);
  if (isSent) return (n ? dispName_(n) + ' ' : '') + '<' + selfEmail_() + '>';
  return fmtOne_(raw);
}

function decodeWord_(s) {
  return String(s).replace(/=\?UTF-8\?B\?([^?]+)\?=/gi, function (_, b) {
    try { return Utilities.newBlob(Utilities.base64Decode(b)).getDataAsString('UTF-8'); } catch (e) { return _; }
  });
}
function attName_(p) {
  var m = String(p.contentDisposition || p.contentType || '').match(/filename\s*=\s*"?([^";]+)"?/i) ||
          String(p.contentType || '').match(/name\s*=\s*"?([^";]+)"?/i);
  return m ? decodeWord_(m[1]) : '(未命名附件)';
}

function buildEml_(doc, skipAtt) {
  var subject = String(scalar_(doc.Subject));
  var isSent = SRC_FOLDER.indexOf('Sent') >= 0;
  var rawFrom = String(scalar_(doc.INetFrom || doc.InetFrom || doc.From || doc.Principal));
  var rawTo = doc.InetSendTo || doc.INetSendTo || doc.SendTo;
  var rawCc = doc.InetCopyTo || doc.INetCopyTo || doc.CopyTo;
  var from = fmtFrom_(rawFrom, isSent);
  var to = fmtList_(rawTo);
  var cc = fmtList_(rawCc);
  var notesNote = 'X-Notes-From: ' + hdr_(rawFrom.replace(/[\r\n]/g, ' '));
  var dateRaw = String(scalar_(doc.PostedDate || doc.DeliveredDate || doc['$Created'] || ''));
  var dm = dateRaw.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/);
  var d = dm ? new Date(Date.UTC(+dm[1], +dm[2] - 1, +dm[3], +dm[4], +dm[5], +dm[6])) : new Date();
  var dateHdr = Utilities.formatDate(d, 'GMT', "EEE, dd MMM yyyy HH:mm:ss 'GMT'");
  var parts = bodyParts_(doc.Body);
  var dropped = [];
  if (skipAtt) {
    parts = parts.filter(function (p) {
      if (!/^\s*attachment/i.test(String(p.contentDisposition || ''))) return true;
      var nm = attName_(p);
      // skipAtt === 'archives'：只略過壓縮檔；其他值（true）：略過全部附件
      if (skipAtt === 'archives' && !/\.(zip|rar|7z|gz|tgz|tar|bz2|cab|iso)$/i.test(nm)) return true;
      dropped.push(nm);
      return false;
    });
  }
  var lines = [
    'From: ' + from,
    'To: ' + (to || 'undisclosed-recipients:;'),
  ];
  if (cc) lines.push('Cc: ' + cc);
  lines.push(notesNote);
  if (dropped.length) lines.push('X-Verse-Dropped-Attachments: ' + hdr_(dropped.join(' | ').replace(/[\r\n]/g, ' ')));
  lines.push('Subject: ' + hdr_(subject), 'Date: ' + dateHdr,
    'Message-ID: <' + String(doc['@unid'] || Utilities.getUuid()) + '@verse.invalid>',
    'MIME-Version: 1.0');
  if (!parts.length) {
    lines.push('Content-Type: text/plain; charset=UTF-8', 'Content-Transfer-Encoding: base64', '',
      wrap_(b64_(typeof doc.Body === 'string' ? doc.Body : '(empty)')));
  } else {
    emitNode_(buildTree_(parts), lines);
  }
  return { eml: lines.join('\r\n'), subject: subject, unid: String(doc['@unid'] || ''), dropped: dropped };
}

// ---------- Gmail ----------
function ensureLabel_(name) {
  var ls = Gmail.Users.Labels.list('me').labels || [];
  for (var i = 0; i < ls.length; i++) if (ls[i].name === name) return ls[i].id;
  return Gmail.Users.Labels.create({ name: name, labelListVisibility: 'labelShow', messageListVisibility: 'show' }, 'me').id;
}

// ---------- 進入點 ----------
function step1_testLogin() {
  var mail = login_();
  Logger.log('登入 OK，cookie：' + Object.keys(JAR).join(', '));
  Logger.log('mailfile：' + mail);
}

function step2_listFolder() {
  var mail = login_();
  var f = resolveSrc_(mail, SRC_FOLDER);
  if (!f) throw new Error('找不到資料夾 ' + SRC_FOLDER);
  var l = listUnids_(mail, f.unid, LIMIT);
  Logger.log('資料夾 ' + f.title + ' 共 ' + l.total + ' 封；前 ' + l.unids.length + ' 封 UNID：\n' + l.unids.join('\n'));
  l.unids.forEach(function (u) {
    var d = getDoc_(mail, u);
    Logger.log(u + ' | ' + scalar_(d.Subject));
  });
}

function importEml_(eml, labelId) {
  var blob = Utilities.newBlob(eml, 'message/rfc822', 'm.eml');
  return Gmail.Users.Messages['import']({ labelIds: [labelId] }, 'me', blob, { neverMarkSpam: true });
}

// 列出整個檢視/資料夾的 UNID（分頁）
function listAllUnids_(mail, viewKey) {
  var all = [], start = 1, total = null;
  while (true) {
    var d = getJson_(mail, mail + '/' + encodeURIComponent(viewKey).replace(/%24/g, '$') +
      '?ReadViewEntries&outputformat=JSON&count=500&start=' + start);
    if (total === null) total = parseInt(d['@toplevelentries'], 10) || 0;
    var ve = d.viewentry || [];
    if (!Array.isArray(ve)) ve = [ve];
    var got = ve.map(function (e) { return e['@unid']; }).filter(String);
    if (!got.length) break;
    all = all.concat(got);
    start += ve.length;
    if (all.length >= total) break;
  }
  return all;
}

// 去重記錄：只記 UNID，分段存進指令碼屬性（單一值上限約 9KB）
var CHUNK = 8000;
function loadDone_() {
  var p = PropertiesService.getScriptProperties(), all = p.getProperties(), set = {};
  Object.keys(all).forEach(function (k) {
    if (/^DONE_\d+$/.test(k)) all[k].split(',').forEach(function (u) { if (u) set[u] = 1; });
  });
  if (all['IMPORTED']) { // 舊格式（原型）遷移
    try { Object.keys(JSON.parse(all['IMPORTED'])).forEach(function (u) { set[u] = 1; }); } catch (e) {}
  }
  return set;
}
function saveDone_(set) {
  var p = PropertiesService.getScriptProperties();
  Object.keys(p.getProperties()).forEach(function (k) { if (/^DONE_\d+$/.test(k)) p.deleteProperty(k); });
  p.deleteProperty('IMPORTED');
  var ids = Object.keys(set), chunk = [], len = 0, n = 0;
  ids.forEach(function (u) {
    if (len + u.length + 1 > CHUNK) { p.setProperty('DONE_' + (n++), chunk.join(',')); chunk = []; len = 0; }
    chunk.push(u); len += u.length + 1;
  });
  if (chunk.length) p.setProperty('DONE_' + n, chunk.join(','));
}

// 正式進入點：每次處理一批，時間到就停，下次（定時觸發或手動）接續
function runImport() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(0)) { Logger.log('上一次還在執行，略過本次'); return { ok: 0, fail: 0, fails: [] }; }
  try {
    var t0 = Date.now();
    var mail = login_();
    var f = resolveSrc_(mail, SRC_FOLDER);
    if (!f) throw new Error('找不到資料夾 ' + SRC_FOLDER);
    var all = listAllUnids_(mail, f.unid);
    var done = loadDone_();
    var todo = all.filter(function (u) { return !done[u]; });
    Logger.log(SRC_FOLDER + ' 共 ' + all.length + ' 封，已匯入 ' + (all.length - todo.length) + '，待處理 ' + todo.length);
    if (!todo.length) return { ok: 0, fail: 0, fails: [] };
    var labelId = ensureLabel_(GMAIL_LABEL);
    var ok = 0, fail = 0, left = 0, fails = [];
    for (var i = 0; i < todo.length; i++) {
      if (Date.now() - t0 > BUDGET_MS) { left = todo.length - i; break; }
      var u = todo[i];
      try {
        var docu = getDoc_(mail, u);
        var m = buildEml_(docu), res;
        try {
          res = importEml_(m.eml, labelId);
        } catch (e1) {
          if (!/Invalid attachment/i.test(String(e1))) throw e1;
          // Gmail 擋附件：先只略過壓縮檔，仍被拒才略過全部附件；內文一律保留
          m = buildEml_(docu, 'archives');
          try {
            res = importEml_(m.eml, labelId);
          } catch (e2) {
            if (!/Invalid attachment/i.test(String(e2))) throw e2;
            m = buildEml_(docu, true);
            res = importEml_(m.eml, labelId);
          }
          Logger.log('⚠ Gmail 拒收附件，已略過：' + m.dropped.join(' | '));
        }
        done[u] = 1; ok++;
        Logger.log('✓ ' + m.subject + (m.dropped.length ? '（略過 ' + m.dropped.length + ' 個附件）' : ''));
      } catch (e) { fail++; fails.push(u + ' ' + String(e).slice(0, 200)); Logger.log('✗ ' + u + ' ' + e); }
    }
    saveDone_(done);
    Logger.log('完成：成功 ' + ok + '、失敗 ' + fail + (left ? '、時間用完，剩 ' + left + ' 封留待下次' : '') +
      '（唯讀：不會動 Verse 裡的信）');
    return { ok: ok, fail: fail, left: left, fails: fails };
  } finally { lock.releaseLock(); }
}

function step3_importToGmail() { runImport(); }

// ---------- 失敗通知 ----------
// 收件人：指令碼屬性 NOTIFY_TO（自己新增，填你要收通知的信箱）。沒設定就只寫記錄、不寄信。
var ALERT_COOLDOWN_MS = 6 * 3600 * 1000; // 同一種狀況 6 小時內最多通知一次

function notify_(key, subject, body) {
  var p = PropertiesService.getScriptProperties();
  var to = p.getProperty('NOTIFY_TO');
  if (!to) { Logger.log('（未設定 NOTIFY_TO，不寄通知）' + subject); return; }
  var lastKey = p.getProperty('ALERT_KEY'), lastAt = Number(p.getProperty('ALERT_AT') || 0);
  if (lastKey === key && Date.now() - lastAt < ALERT_COOLDOWN_MS) { Logger.log('（冷卻中，略過重複通知）' + subject); return; }
  MailApp.sendEmail(to.trim(), '[Verse→Gmail] ' + subject, body);
  p.setProperty('ALERT_KEY', key);
  p.setProperty('ALERT_AT', String(Date.now()));
}

// 觸發器呼叫這個：整次拋錯、或有任何一封上傳失敗，都寄通知；之後正常就清掉冷卻
function scheduledRun() {
  var res = null, err = null;
  try { res = runImport(); } catch (e) { err = String(e); }
  var p = PropertiesService.getScriptProperties();
  if (err) {
    notify_('ERR:' + err.slice(0, 80), '同步失敗', '執行 runImport 時出錯：\n' + err +
      '\n\n常見原因：Verse 密碼變更（請更新指令碼屬性 HCL_PASSWORD）、授權過期（手動執行一次 runImport 重新授權）。');
    throw new Error(err); // 讓「執行作業」顯示失敗，Google 內建通知也會觸發
  }
  if (res && res.fail > 0) {
    notify_('PARTIAL', '有 ' + res.fail + ' 封信上傳失敗', '本次成功 ' + res.ok + '、失敗 ' + res.fail + '。失敗的信（UNID 與原因）：\n' +
      res.fails.join('\n') + '\n\n這些信下次執行會自動重試。');
  } else {
    p.deleteProperty('ALERT_KEY'); p.deleteProperty('ALERT_AT'); // 恢復正常：下次失敗立刻通知
  }
}

// 手動測試通知信有沒有寄得到（先設好 NOTIFY_TO）
function testNotify() {
  var p = PropertiesService.getScriptProperties();
  p.deleteProperty('ALERT_KEY'); p.deleteProperty('ALERT_AT');
  notify_('TEST', '測試通知', '這是測試信。收到代表失敗通知會正常寄到這個信箱。');
}

// 定時觸發：每小時一次（需 appsscript.json 有 script.scriptapp、script.send_mail 權限）
function installTrigger() {
  removeTriggers();
  ScriptApp.newTrigger('scheduledRun').timeBased().everyHours(1).create();
  Logger.log('已安裝：scheduledRun 每小時執行一次（含失敗通知）');
}
function removeTriggers() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    var h = t.getHandlerFunction();
    if (h === 'runImport' || h === 'scheduledRun') ScriptApp.deleteTrigger(t);
  });
}

// 修好寄件人後要重匯：先到 Gmail 刪掉測試標籤下的信，再執行這個清掉去重記錄
function resetImported() {
  var p = PropertiesService.getScriptProperties();
  Object.keys(p.getProperties()).forEach(function (k) { if (/^DONE_\d+$|^IMPORTED$/.test(k)) p.deleteProperty(k); });
  Logger.log('已清除匯入記錄，下次執行會重新匯入。');
}
