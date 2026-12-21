// Background service worker for Tab Wrapper extension
// Handles tab collection and calls the Vercel backend for organization
// Cross-browser compatible: Chrome, Edge, Firefox, Brave

const BACKEND_URL = 'https://tab-wrapper-khks-projects-0ec29871.vercel.app/api/organize';
const TIP_CAMPAIGN_URL = 'https://tab-wrapper-khks-projects-0ec29871.vercel.app/api/tip-campaign';
const TIP_PAGE_URL = 'https://tab-wrapper-khks-projects-0ec29871.vercel.app/tip';
const ANALYTICS_URL = 'https://tab-wrapper-khks-projects-0ec29871.vercel.app/api/analytics';

// Cross-browser API wrapper
const api = typeof browser !== 'undefined' ? browser : chrome;

// Check if tabGroups API is available
const hasTabGroupsAPI = () => {
    return typeof api.tabGroups !== 'undefined' || typeof api.tabs.group !== 'undefined';
};

// Anonymous install id: random, stored only on this device. Used to count
// unique installs / daily actives without identifying the person.
async function getInstallId() {
    const stored = await api.storage.local.get(['twInstallId']);
    if (stored.twInstallId) return stored.twInstallId;
    const id = (crypto.randomUUID ? crypto.randomUUID() : `id-${Date.now()}-${Math.random().toString(16).slice(2)}`);
    await api.storage.local.set({ twInstallId: id });
    return id;
}

function browserFamily() {
    const ua = (typeof navigator !== 'undefined' && navigator.userAgent) || '';
    if (/Edg\//.test(ua)) return 'edge';
    if (/Firefox\//.test(ua)) return 'firefox';
    if (/Chrome\//.test(ua)) return 'chrome';
    if (/Safari\//.test(ua)) return 'safari';
    return 'unknown';
}

function sendAnalyticsEvent(event, meta) {
    return getInstallId().then(installId => fetch(ANALYTICS_URL, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-Install-Id': installId,
            'X-Extension-Version': api.runtime.getManifest().version,
            'X-Browser-Family': browserFamily()
        },
        body: JSON.stringify({ event, installId, meta: meta || {} })
    }).then(r => r.ok).catch(() => false));
}

// Listen for messages from popup
api.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message.action === 'analyticsEvent') {
        sendAnalyticsEvent(message.event).then(() => sendResponse({ success: true }));
        return true;
    }
    if (message.action === 'organizeTabs') {
        organizeTabsWithAI().then(result => {
            sendResponse(result);
        }).catch(error => {
            console.error('Tab Wrapper: organizeTabsWithAI failed:', error);
            sendResponse({
                success: false,
                error: error.message || 'Internal error occurred while organizing tabs'
            });
        });
        return true; // Keep channel open for async response
    }
});

async function organizeTabsWithAI() {
    try {
        // Step 1: Get tabs from the last focused normal window
        let targetWindow;
        try {
            targetWindow = await api.windows.getLastFocused({ populate: true });
        } catch (e) {
            console.warn('Tab Wrapper: Could not get last focused window:', e.message);
        }
        
        if (!targetWindow || targetWindow.type.trim() !== 'normal') {
            const windows = await api.windows.getAll({ populate: true });
            const normalWindow = windows.find(w => w.type && w.type.trim() === 'normal');
            if (normalWindow) targetWindow = normalWindow;
        }
        
        if (!targetWindow) {
            throw new Error('Could not find a normal browser window');
        }
        
        const tabs = targetWindow.tabs || [];
        const scriptableTabs = tabs.filter(tab => 
            tab.url && (tab.url.startsWith('http://') || tab.url.startsWith('https://'))
        );

        if (scriptableTabs.length < 2) {
            sendAnalyticsEvent('organize_error');
            return {
                success: false,
                error: 'Need at least 2 web pages to organize.'
            };
        }

        // Step 2: Call the Vercel backend, which keeps the API key and model
        // selection off the client.
        const payload = JSON.stringify({
            tabs: scriptableTabs.map(tab => ({
                id: tab.id,
                title: tab.title || 'Untitled',
                url: tab.url
            }))
        });

        // A cold serverless start can drop the first outbound call. Retry once
        // before surfacing anything, so the user never sees a spurious failure.
        let response;
        let data;
        const maxAttempts = 2;

        for (let attempt = 1; attempt <= maxAttempts; attempt++) {
            try {
                response = await fetch(BACKEND_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: payload
                });
            } catch (fetchError) {
                console.error(`Tab Wrapper: Network error on attempt ${attempt}:`, fetchError);
                if (attempt < maxAttempts) {
                    await new Promise(r => setTimeout(r, 1200));
                    continue;
                }
                throw new Error('Connection to backend failed. Check your Vercel deployment.');
            }

            const raw = await response.text();
            try {
                data = JSON.parse(raw);
            } catch (parseError) {
                console.error('Tab Wrapper: Backend returned non-JSON response:', raw);
                throw new Error('Server returned HTML error. Please ensure Vercel deployment is finished.');
            }

            // Retry transient server-side failures (503, 502, 504, 429)
            const transient = [429, 502, 503, 504].includes(response.status);
            if (transient && attempt < maxAttempts) {
                console.warn(`Tab Wrapper: Backend returned ${response.status}, retrying...`);
                await new Promise(r => setTimeout(r, 1500));
                continue;
            }
            break;
        }

        if (!response.ok) {
            throw new Error(data.error || `Backend error: ${response.status}`);
        }

        if (!data.success || !data.groups) {
            throw new Error(data.error || 'Failed to get groups from backend');
        }

        // Step 3: Clear existing groups and create new ones
        await clearExistingGroups(targetWindow.id);
        const createdGroups = await createTabGroups(data.groups, targetWindow.id);
        
        sendAnalyticsEvent('organize_success', { tabs: scriptableTabs.length, groups: createdGroups.length });
        return {
            success: true,
            groupCount: createdGroups.length,
            message: `Created ${createdGroups.length} tab groups`
        };

    } catch (error) {
        sendAnalyticsEvent('organize_error');
        console.error('Tab Wrapper: Error:', error);
        return { success: false, error: error.message || 'Unknown error.' };
    }
}

async function clearExistingGroups(windowId) {
    try {
        // Check if tabGroups API is available
        if (!hasTabGroupsAPI()) {
            console.warn('Tab Wrapper: tabGroups API not available on this browser');
            return;
        }
        
        const groups = await api.tabGroups.query({ windowId: windowId });
        for (const group of groups) {
            const tabs = await api.tabs.query({ groupId: group.id });
            if (tabs.length > 0) {
                await api.tabs.ungroup(tabs.map(t => t.id));
            }
        }
    } catch (error) {
        console.warn('Tab Wrapper: Error clearing groups:', error);
    }
}

async function createTabGroups(groups, windowId) {
    const createdGroups = [];

    // Check if tabGroups API is available
    if (!hasTabGroupsAPI()) {
        console.error('Tab Wrapper: tabGroups API not available on this browser');
        return createdGroups;
    }

    // Fetch current tabs for the target window to ensure correct mapping
    const currentTabs = await api.tabs.query({ windowId: windowId });
    const scriptableTabs = currentTabs.filter(tab => 
        tab.url && (tab.url.startsWith('http://') || tab.url.startsWith('https://'))
    );

    for (const group of groups) {
        if (!group.tabIds || group.tabIds.length === 0) continue;

        try {
            // Map 1-based indices to actual tab IDs
            const actualTabIds = group.tabIds
                .map(idx => scriptableTabs[idx - 1]?.id)
                .filter(id => id !== undefined);

            if (actualTabIds.length === 0) continue;

            const groupId = await api.tabs.group({ 
                tabIds: actualTabIds,
                createProperties: { windowId: windowId }
            });

            // Use whatever colour Gemini chose. Chrome only accepts its own
            // palette, so normalise the spelling and fall back to the browser
            // default if the model returned something unrecognised.
            const CHROME_COLORS = ['grey', 'blue', 'red', 'yellow', 'green', 'pink', 'purple', 'cyan', 'orange'];
            let groupColor = String(group.color || '').toLowerCase().trim();
            if (groupColor === 'gray') groupColor = 'grey';

            const update = { title: group.groupName };
            if (CHROME_COLORS.includes(groupColor)) {
                update.color = groupColor;
            }

            await api.tabGroups.update(groupId, update);

            createdGroups.push({ id: groupId, name: group.groupName });
        } catch (error) {
            console.error(`Tab Wrapper: Failed to create group "${group.groupName}":`, error.message);
        }
    }
    return createdGroups;
}

// ---------------------------------------------------------------------------
// Support-tip campaigns
//
// The owner triggers a campaign from /admin on the backend. This worker
// polls every 5 minutes; a campaign this install has not shown yet opens
// /tip in a new tab exactly once. If the extension was offline (no poll
// for over 10 minutes) when the campaign started, opening is deferred by
// a 5-minute cooldown handled here in the extension, not the backend.
// ---------------------------------------------------------------------------

const TIP_POLL_ALARM = 'tw-tip-poll';
const TIP_OPEN_ALARM = 'tw-tip-open';
const TIP_POLL_PERIOD_MIN = 5;
const TIP_COOLDOWN_MS = 5 * 60 * 1000;
const TIP_OFFLINE_GAP_MS = 10 * 60 * 1000;

async function tipState() {
    const stored = await api.storage.local.get([
        'twLastPollAt', 'twShownCampaignId', 'twPendingCampaignId'
    ]);
    return {
        lastPollAt: stored.twLastPollAt || 0,
        shownCampaignId: stored.twShownCampaignId || null,
        pendingCampaignId: stored.twPendingCampaignId || null
    };
}

async function saveTipState(patch) {
    await api.storage.local.set(patch);
}

async function fetchTipCampaign() {
    const installId = await getInstallId();
    const response = await fetch(TIP_CAMPAIGN_URL, {
        cache: 'no-store',
        headers: {
            'X-Install-Id': installId,
            'X-Extension-Version': api.runtime.getManifest().version,
            'X-Browser-Family': browserFamily()
        }
    });
    if (!response.ok) throw new Error(`Tip campaign check failed: ${response.status}`);
    return response.json();
}

async function openTipPage(campaign) {
    sendAnalyticsEvent('tip_opened');
    // Use the backend-signed tipUrl (contains a short-lived token bound to
    // this install). A uid placed in the URL by a user is never trusted.
    const url = (campaign && campaign.tipUrl) ? campaign.tipUrl : TIP_PAGE_URL;
    await saveTipState({ twShownCampaignId: campaign.campaignId, twPendingCampaignId: null });
    await api.tabs.create({ url });
}

async function pollTipCampaign() {
    const state = await tipState();
    const now = Date.now();
    let campaign;
    try {
        campaign = await fetchTipCampaign();
    } catch (error) {
        console.warn('Tab Wrapper: tip campaign poll failed:', error.message);
        return;
    }

    if (!campaign.active || !campaign.campaignId) {
        if (state.pendingCampaignId) {
            api.alarms.clear(TIP_OPEN_ALARM);
            await saveTipState({ twPendingCampaignId: null });
        }
        await saveTipState({ twLastPollAt: now });
        return;
    }

    // This install muted support for 30 days: never open the page, and mark
    // the campaign as seen so it isn't retried every poll during the mute.
    if (campaign.muted) {
        await saveTipState({
            twLastPollAt: now,
            twShownCampaignId: campaign.campaignId,
            twPendingCampaignId: null
        });
        api.alarms.clear(TIP_OPEN_ALARM);
        return;
    }

    if (campaign.campaignId === state.shownCampaignId ||
        campaign.campaignId === state.pendingCampaignId) {
        await saveTipState({ twLastPollAt: now });
        return;
    }

    const wasOffline = !state.lastPollAt || (now - state.lastPollAt > TIP_OFFLINE_GAP_MS);
    if (wasOffline) {
        // Extension missed the trigger moment: cooldown before opening.
        await saveTipState({ twPendingCampaignId: campaign.campaignId, twLastPollAt: now });
        api.alarms.create(TIP_OPEN_ALARM, { when: now + TIP_COOLDOWN_MS });
        return;
    }

    await saveTipState({ twLastPollAt: now });
    await openTipPage(campaign);
}

async function openPendingTipCampaign() {
    const state = await tipState();
    if (!state.pendingCampaignId || state.pendingCampaignId === state.shownCampaignId) return;
    let campaign;
    try {
        campaign = await fetchTipCampaign();
    } catch (error) {
        console.warn('Tab Wrapper: tip cooldown check failed:', error.message);
        return;
    }
    await saveTipState({ twLastPollAt: Date.now() });
    if (campaign.active && !campaign.muted && campaign.campaignId === state.pendingCampaignId) {
        await openTipPage(campaign);
    } else {
        await saveTipState({ twPendingCampaignId: null, twShownCampaignId: state.pendingCampaignId });
    }
}

function ensureTipPollAlarm() {
    try {
        api.alarms.create(TIP_POLL_ALARM, { periodInMinutes: TIP_POLL_PERIOD_MIN });
    } catch (error) {
        console.warn('Tab Wrapper: could not schedule tip poll:', error.message);
    }
}

ensureTipPollAlarm();

api.runtime.onInstalled.addListener((details) => {
    ensureTipPollAlarm();
    getInstallId().then(installId => {
        try {
            api.runtime.setUninstallURL(
                `${ANALYTICS_URL}/uninstall?installId=${encodeURIComponent(installId)}&version=${encodeURIComponent(api.runtime.getManifest().version)}`
            );
        } catch (e) { /* uninstall pings are best-effort */ }
    });
    sendAnalyticsEvent(details && details.reason === 'update' ? 'update' : 'install');
    sendAnalyticsEvent('daily_active');
    pollTipCampaign().catch(error => console.warn('Tab Wrapper: initial tip poll failed:', error.message));
});

api.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === TIP_POLL_ALARM) {
        pollTipCampaign().catch(error => console.warn('Tab Wrapper: tip poll failed:', error.message));
    } else if (alarm.name === TIP_OPEN_ALARM) {
        openPendingTipCampaign().catch(error => console.warn('Tab Wrapper: tip cooldown open failed:', error.message));
    }
});