/**
 * MM Motors — Google Sheet sync endpoint
 *
 * Paste this into the sales spreadsheet (Extensions → Apps Script), set SHARED_SECRET
 * below, then deploy it as a web app. The backend posts one sale at a time to it.
 * Setup steps are in DEPLOY.md → "Step 8 — Google Sheet sync".
 *
 * Rows are matched on INVOICE NUMBER (column AE), which the app writes and which is
 * unique per sale. CHASSIS NUMBER (column K) is the fallback, for rows written before
 * that column existed — their first sync finds them by chassis and fills AE in.
 * A blank value never matches, because every blank would match every other.
 */

// Must match SHEETS_WEBHOOK_SECRET in Render. Change it here and there together.
var SHARED_SECRET = 'PUT-THE-SAME-LONG-RANDOM-STRING-HERE';

// The tab to write to, by its gid (the number in the sheet's URL). Survives renaming.
var SHEET_GID = 30546625;

// Column holding the invoice number, the key an existing row is found by.
// Must match SHEET_INVOICE_COL in common.py.
var INVOICE_COL = 'AE';

// Column holding the chassis number, the fallback key for rows that predate INVOICE_COL.
var CHASSIS_COL = 'K';

// First row of data: row 1 is the header.
var FIRST_DATA_ROW = 2;

function doPost(e) {
  var lock = LockService.getScriptLock();
  // Two sales saved at the same moment must not append onto the same row.
  if (!lock.tryLock(30000)) return _json({ ok: false, error: 'busy' });
  try {
    var body = JSON.parse(e.postData.contents);
    if (body.secret !== SHARED_SECRET) return _json({ ok: false, error: 'bad secret' });

    var sheet = _sheetByGid(SHEET_GID);
    if (!sheet) return _json({ ok: false, error: 'sheet gid ' + SHEET_GID + ' not found' });

    var invoice = String(body.invoice || '').trim();
    var chassis = String(body.chassis || '').trim();
    var found   = (invoice && _findRow(sheet, INVOICE_COL, invoice)) ||
                  // Fallback only for rows with no invoice yet: a row already carrying another
                  // sale's invoice is that sale's, even if a mistyped chassis matches it.
                  (chassis && _findRow(sheet, CHASSIS_COL, chassis, INVOICE_COL)) || 0;

    if (body.action === 'delete') {
      if (!found) return _json({ ok: true, action: 'nothing to delete' });
      sheet.deleteRow(found);
      return _json({ ok: true, action: 'deleted', row: found });
    }

    var row = found || sheet.getLastRow() + 1;
    if (!found && row < FIRST_DATA_ROW) row = FIRST_DATA_ROW;

    // body.cells is { "B": value, "C": value, ... } — the backend owns the mapping, so
    // only one place has to change if a column moves.
    var cells = body.cells || {};
    for (var letter in cells) {
      if (!Object.prototype.hasOwnProperty.call(cells, letter)) continue;
      var value = cells[letter];
      if (value === null || value === undefined) continue;   // leave that cell alone
      sheet.getRange(letter + row).setValue(value);
    }
    return _json({ ok: true, action: found ? 'updated' : 'appended', row: row });
  } catch (err) {
    return _json({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}

/** Reachable in a browser to check the deployment is live. Reveals no data. */
function doGet() {
  return _json({ ok: true, service: 'MM Motors sheet sync' });
}

function _sheetByGid(gid) {
  var sheets = SpreadsheetApp.getActiveSpreadsheet().getSheets();
  for (var i = 0; i < sheets.length; i++) {
    if (sheets[i].getSheetId() === gid) return sheets[i];
  }
  return null;
}

// blankCol (optional): only match rows where that column is empty.
function _findRow(sheet, col, value, blankCol) {
  var last = sheet.getLastRow();
  if (last < FIRST_DATA_ROW) return 0;
  var values = sheet.getRange(col + FIRST_DATA_ROW + ':' + col + last).getValues();
  var blanks = blankCol ? sheet.getRange(blankCol + FIRST_DATA_ROW + ':' + blankCol + last).getValues() : null;
  var needle = value.toUpperCase();
  for (var i = 0; i < values.length; i++) {
    if (blanks && String(blanks[i][0]).trim() !== '') continue;
    if (String(values[i][0]).trim().toUpperCase() === needle) return i + FIRST_DATA_ROW;
  }
  return 0;
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
