/**
 * MM Motors — nightly backup to Google Drive
 *
 * Every night it saves three kinds of file in one Drive folder:
 *   mmmotors_full_….zip    every record. This is the one to restore. Kept KEEP_DAYS days.
 *   mmmotors_photos_….zip  photos added since the last run. NEVER deleted: a restore needs
 *                          the full file plus ALL the photo files.
 *   mmmotors_backup_….zip  Excel copy for reading; can't be restored. Kept KEEP_DAYS days.
 * Setup steps are in DEPLOY.md → "Step 9 — Nightly Google Drive backup".
 *
 * Use a NEW Apps Script project (script.google.com → New project), not the sheet-sync one.
 */

// Must match BACKUP_KEY in Render (at least 32 characters). Change it here and there together.
var BACKUP_KEY = 'PUT-THE-SAME-LONG-RANDOM-STRING-HERE';

// Your Render backend URL, no trailing slash.
var API_URL = 'https://YOUR-BACKEND.onrender.com';

// Drive folder the ZIPs go into (created on first run if missing).
var FOLDER_NAME = 'MM Motors Backups';

// How many days of full and Excel files to keep; older ones go to Drive's trash. Photo files stay.
var KEEP_DAYS = 30;

/** Run once by hand after pasting: authorises Drive + network access and adds the nightly trigger. */
function setup() {
  // Google's consent screen lets each permission be unticked; without "Connect to an
  // external service" every backup fails. This re-asks for anything missing.
  ScriptApp.requireAllScopes(ScriptApp.AuthMode.FULL);
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'runBackup') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('runBackup').timeBased().everyDays(1).atHour(2).inTimezone('Asia/Kolkata').create();
  PropertiesService.getScriptProperties().deleteProperty('lastPhoto');   // copy every photo again
  runBackup();   // first backup now, so you can see it worked
}

function runBackup() {
  // Wake the server first: Render's free tier sleeps and the first request can be slow.
  try { UrlFetchApp.fetch(API_URL + '/ready', { muteHttpExceptions: true }); } catch (e) {}

  var folder = _folder();
  var stamp = Utilities.formatDate(new Date(), 'Asia/Kolkata', 'yyyy-MM-dd_HHmm');
  folder.createFile(_get('/api/backup/auto/full').getBlob().setName('mmmotors_full_' + stamp + '.zip'));

  // The position is saved after every part, so a run that is cut off carries on next time.
  var props = PropertiesService.getScriptProperties();
  for (var part = 1; ; part++) {
    var res = _get('/api/backup/auto/photos?after=' + (props.getProperty('lastPhoto') || ''));
    if (res.getResponseCode() === 204) break;
    var last = '', headers = res.getHeaders();
    for (var h in headers) if (h.toLowerCase() === 'x-last-photo') last = headers[h];
    if (!last) throw new Error('MM Motors backup failed: the photo reply had no position');
    folder.createFile(res.getBlob().setName('mmmotors_photos_' + stamp + '_' + part + '.zip'));
    props.setProperty('lastPhoto', last);
  }

  folder.createFile(_get('/api/backup/auto').getBlob().setName('mmmotors_backup_' + stamp + '.zip'));
  _prune(folder);
}

/** GET with 3 tries. Throwing makes Apps Script email the script owner about the failed run. */
function _get(path) {
  var lastErr = '';
  for (var attempt = 1; attempt <= 3; attempt++) {
    try {
      var res = UrlFetchApp.fetch(API_URL + path, {
        headers: { 'X-Backup-Key': BACKUP_KEY },
        muteHttpExceptions: true,
      });
      if (res.getResponseCode() === 200 || res.getResponseCode() === 204) return res;
      lastErr = 'HTTP ' + res.getResponseCode() + ': ' + res.getContentText().slice(0, 200);
    } catch (e) {
      lastErr = String(e);
    }
    Utilities.sleep(20000);
  }
  throw new Error('MM Motors backup failed: ' + path + ' ' + lastErr);
}

function _folder() {
  var it = DriveApp.getFoldersByName(FOLDER_NAME);
  return it.hasNext() ? it.next() : DriveApp.createFolder(FOLDER_NAME);
}

function _prune(folder) {
  var cutoff = new Date(Date.now() - KEEP_DAYS * 24 * 3600 * 1000);
  var files = folder.getFiles();
  while (files.hasNext()) {
    var f = files.next();
    if (/^mmmotors_(full|backup)_.*\.zip$/.test(f.getName()) && f.getDateCreated() < cutoff) f.setTrashed(true);
  }
}
