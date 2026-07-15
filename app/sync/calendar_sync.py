"""Pull calendar events from Microsoft Graph API or Google Calendar API."""

from datetime import datetime, timezone, timedelta

import httpx


async def fetch_microsoft_calendar(
    access_token: str, delta_link: str | None = None
) -> dict:
    """Fetch calendar events from Microsoft Graph. Uses delta for incremental sync.

    Returns dict with 'events' list and 'delta_link' for next sync.
    """
    if delta_link:
        url = delta_link
    else:
        # Initial sync: current semester window (6 months)
        now = datetime.now(timezone.utc)
        start = now.isoformat()
        end = (now + timedelta(days=180)).isoformat()
        url = (
            f"https://graph.microsoft.com/v1.0/me/calendarView"
            f"?startDateTime={start}&endDateTime={end}"
            f"&$select=subject,start,end,location,recurrence,categories,isAllDay"
            f"&$top=100"
            f"&$orderby=start/dateTime"
        )

    events = []
    async with httpx.AsyncClient() as client:
        while url:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {access_token}"}
            )
            response.raise_for_status()
            data = response.json()
            events.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
            new_delta_link = data.get("@odata.deltaLink")

    return {
        "events": events,
        "delta_link": new_delta_link or delta_link,
    }


async def fetch_google_calendar(
    access_token: str, sync_token: str | None = None
) -> dict:
    """Fetch calendar events from Google Calendar API.

    Returns dict with 'events' list and 'sync_token' for incremental sync.
    """
    url = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

    if sync_token:
        params = {"syncToken": sync_token}
    else:
        now = datetime.now(timezone.utc)
        params = {
            "timeMin": now.isoformat(),
            "timeMax": (now + timedelta(days=180)).isoformat(),
            "maxResults": 250,
            "singleEvents": True,
            "orderBy": "startTime",
        }

    events = []
    async with httpx.AsyncClient() as client:
        while True:
            response = await client.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
            data = response.json()
            events.extend(data.get("items", []))

            page_token = data.get("nextPageToken")
            if page_token:
                params["pageToken"] = page_token
            else:
                break

    return {
        "events": events,
        "sync_token": data.get("nextSyncToken"),
    }
