"""Pull emails from Microsoft Graph API or Gmail API."""

import asyncio

import httpx


async def fetch_microsoft_emails(access_token: str, delta_link: str | None = None) -> dict:
    """Fetch emails from Microsoft Graph. Uses delta query for incremental sync.

    Returns dict with 'messages' list and 'delta_link' for next sync.
    """
    if delta_link:
        url = delta_link
    else:
        # Initial sync: get last 30 days of emails
        url = (
            "https://graph.microsoft.com/v1.0/me/messages"
            "?$select=subject,from,receivedDateTime,body,isRead"
            "&$top=50"
            "&$orderby=receivedDateTime desc"
        )

    messages = []
    async with httpx.AsyncClient() as client:
        while url:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {access_token}"}
            )
            response.raise_for_status()
            data = response.json()
            messages.extend(data.get("value", []))

            # Follow pagination
            url = data.get("@odata.nextLink")

            # Save delta link for incremental sync
            new_delta_link = data.get("@odata.deltaLink")

    return {
        "messages": messages,
        "delta_link": new_delta_link or delta_link,
    }


async def fetch_google_emails(access_token: str, page_token: str | None = None) -> dict:
    """Fetch emails from Gmail API.

    Paginates through all messages and fetches metadata in parallel batches.
    Returns dict with 'messages' list.
    """
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    headers = {"Authorization": f"Bearer {access_token}"}

    # Phase 1: collect all message IDs across all pages
    all_ids = []
    params = {"maxResults": 100}
    if page_token:
        params["pageToken"] = page_token

    async with httpx.AsyncClient(timeout=30.0) as client:
        next_token = True  # truthy to enter loop
        while next_token:
            response = await client.get(url, params=params, headers=headers)
            if response.status_code == 429 or response.status_code == 403:
                # Rate limited — wait and retry
                await asyncio.sleep(2)
                response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
            all_ids.extend(data.get("messages", []))

            next_token = data.get("nextPageToken")
            if next_token:
                params["pageToken"] = next_token
                await asyncio.sleep(0.1)  # small delay between pages

        # Phase 2: fetch full metadata in parallel batches of 10 (avoid rate limits)
        messages = []
        batch_size = 10
        for i in range(0, len(all_ids), batch_size):
            batch = all_ids[i : i + batch_size]
            tasks = [
                client.get(
                    f"{url}/{stub['id']}",
                    params={"format": "metadata", "metadataHeaders": ["Subject", "From", "Date"]},
                    headers=headers,
                )
                for stub in batch
            ]
            responses = await asyncio.gather(*tasks, return_exceptions=True)
            for resp in responses:
                if isinstance(resp, httpx.Response) and resp.status_code == 200:
                    messages.append(resp.json())
            await asyncio.sleep(0.2)  # pace between batches

    return {
        "messages": messages,
    }
