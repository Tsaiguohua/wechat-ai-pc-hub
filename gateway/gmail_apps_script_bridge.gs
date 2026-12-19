/**
 * Google Apps Script -> Self-Hosted WeChat AI PC Hub read-only Gmail push bridge
 *
 * Setup:
 * 1. Open https://script.google.com/ -> New project -> paste this file and save.
 * 2. Replace GATEWAY_INGEST_URL and MAIL_BRIDGE_SECRET with your own values.
 * 3. Run `syncRecentGmailToGateway` once to grant read-only Gmail permission.
 * 4. Run `setupTrigger15Min` once to sync new inbox emails every 15 minutes.
 */

const GATEWAY_INGEST_URL = 'https://pc.example.com/api/v1/mail/ingest';
const MAIL_BRIDGE_SECRET = 'REPLACE_WITH_YOUR_MAIL_BRIDGE_SECRET';
const SEARCH_QUERY = 'in:inbox newer_than:1d';
const MAX_THREADS = 25;
const SEEN_PROP_KEY = 'SENT_MSG_IDS_V1';
const MAX_SEEN_IDS = 200;

function syncRecentGmailToGateway() {
  const props = PropertiesService.getScriptProperties();
  let seenIds = [];
  try {
    seenIds = JSON.parse(props.getProperty(SEEN_PROP_KEY) || '[]');
    if (!Array.isArray(seenIds)) seenIds = [];
  } catch (e) {
    seenIds = [];
  }
  const seenSet = new Set(seenIds);

  const threads = GmailApp.search(SEARCH_QUERY, 0, MAX_THREADS);
  const emails = [];

  for (const thread of threads) {
    const labels = thread.getLabels().map(l => l.getName());
    const messages = thread.getMessages();
    const latest = messages[messages.length - 1];
    if (!latest) continue;

    const msgId = String(latest.getId());
    if (seenSet.has(msgId)) continue;

    let bodyText = '';
    try {
      bodyText = String(latest.getPlainBody() || '')
        .replace(/\r/g, '')
        .replace(/\n{3,}/g, '\n\n')
        .trim()
        .slice(0, 1500);
    } catch (e) {
      bodyText = '';
    }

    const snippet = bodyText.replace(/\s+/g, ' ').slice(0, 240);
    emails.push({
      msg_id: msgId,
      thread_id: String(thread.getId()),
      sender: String(latest.getFrom() || '').slice(0, 240),
      subject: String(latest.getSubject() || '').slice(0, 300),
      snippet: snippet,
      body_preview: bodyText,
      received_at: latest.getDate().toISOString(),
      labels: labels,
    });
  }

  if (emails.length === 0) {
    Logger.log('No new inbox emails to push.');
    return;
  }

  const resp = UrlFetchApp.fetch(GATEWAY_INGEST_URL, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      'X-Mail-Bridge-Key': MAIL_BRIDGE_SECRET,
    },
    payload: JSON.stringify({ emails: emails }),
    muteHttpExceptions: true,
  });

  const code = resp.getResponseCode();
  const body = resp.getContentText();
  Logger.log('Push status=' + code + ' resp=' + body);

  if (code >= 200 && code < 300) {
    for (const item of emails) {
      seenIds.push(item.msg_id);
    }
    const trimmed = seenIds.slice(-MAX_SEEN_IDS);
    props.setProperty(SEEN_PROP_KEY, JSON.stringify(trimmed));
  } else {
    throw new Error('Gateway ingest failed: HTTP ' + code + ' ' + body);
  }
}

function setupTrigger15Min() {
  const existing = ScriptApp.getProjectTriggers();
  for (const t of existing) {
    if (t.getHandlerFunction() === 'syncRecentGmailToGateway') {
      ScriptApp.deleteTrigger(t);
    }
  }
  ScriptApp.newTrigger('syncRecentGmailToGateway')
    .timeBased()
    .everyMinutes(15)
    .create();
  Logger.log('Trigger created: syncRecentGmailToGateway every 15 minutes.');
}
