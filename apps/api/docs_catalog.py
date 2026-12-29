"""The endpoint catalog the in-app API documentation renders.

Kept as data rather than template markup so the page, the tests and any future
OpenAPI export read one description of the API. Every entry carries both
languages: the UI is bilingual and a doc page is mostly prose, so translating
it through the message catalog would mean one giant msgid per paragraph.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    purpose_en: str
    purpose_zh: str
    permission: str = ""
    example: str = ""


@dataclass(frozen=True)
class Group:
    key: str
    title_en: str
    title_zh: str
    intro_en: str
    intro_zh: str
    endpoints: tuple[Endpoint, ...] = field(default_factory=tuple)


GROUPS: tuple[Group, ...] = (
    Group(
        key="account",
        title_en="Account & scope",
        title_zh="账号与范围",
        intro_en="What this key can reach, before you try anything that writes.",
        intro_zh="先确认这把 key 能触达什么，再去尝试写入类操作。",
        endpoints=(
            Endpoint(
                "GET",
                "/me",
                "The key's workspace, granted permissions and account allowlist.",
                "返回这把 key 所属工作区、已授权限与账号白名单。",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/me',
            ),
            Endpoint(
                "GET",
                "/accounts",
                "Connected social accounts this key may act on.",
                "这把 key 可操作的已连接社媒账号。",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/accounts',
            ),
        ),
    ),
    Group(
        key="posts",
        title_en="Posts",
        title_zh="帖子",
        intro_en="Create a draft, then schedule it, or do both in one call. For YouTube, create a draft and confirm the channel, upload notice, visibility and audience in the web composer before scheduling.",
        intro_zh="先建草稿再排期，也可以一次调用直接创建并排期。YouTube 请先创建草稿，在网页编辑器确认频道、上传提示、可见范围和受众后再排期。",
        endpoints=(
            Endpoint(
                "POST",
                "/posts",
                "Create a draft, or a scheduled post when action=schedule.",
                "创建草稿；action=schedule 时直接创建排期帖。",
                "create_posts（排期另需 publish_directly）",
                example=(
                    'curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n'
                    '  -H "Content-Type: application/json" \\\n'
                    '  -d \'{"social_account_id":"<account-uuid>","caption":"Hello","action":"draft"}\' \\\n'
                    "  {base}/posts"
                ),
            ),
            Endpoint(
                "GET",
                "/posts/{post_id}",
                "One post with its aggregate and per-platform status.",
                "单帖的聚合状态与逐平台状态。",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/posts/<post-uuid>',
            ),
            Endpoint(
                "PATCH",
                "/posts/{post_id}",
                "Edit a draft's caption, title, media or first comment.",
                "修改草稿的文案、标题、素材或首条评论。",
                "create_posts",
                example=(
                    'curl -sS -X PATCH -H "Authorization: Bearer $API_KEY" \\\n'
                    '  -H "Content-Type: application/json" \\\n'
                    '  -d \'{"caption":"Revised"}\' {base}/posts/<post-uuid>'
                ),
            ),
            Endpoint(
                "POST",
                "/posts/{post_id}/schedule",
                "Schedule a draft at a given time.",
                "把草稿排到指定时间。",
                "create_posts + publish_directly",
                example=(
                    'curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n'
                    '  -H "Content-Type: application/json" \\\n'
                    '  -d \'{"scheduled_at":"2027-01-05T09:00:00Z"}\' \\\n'
                    "  {base}/posts/<post-uuid>/schedule"
                ),
            ),
            Endpoint(
                "POST",
                "/posts/{post_id}/cancel",
                "Return a scheduled post to draft without publishing.",
                "把已排期帖子退回草稿，不会发布。",
                "create_posts",
                example='curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n  {base}/posts/<post-uuid>/cancel',
            ),
        ),
    ),
    Group(
        key="media",
        title_en="Media",
        title_zh="素材",
        intro_en="Upload once, then reference the returned id from a post.",
        intro_zh="上传一次，然后在帖子里引用返回的 id。",
        endpoints=(
            Endpoint(
                "POST",
                "/media",
                "Upload a file as multipart form data.",
                "以 multipart 表单上传文件。",
                "upload_media",
                example=(
                    'curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n'
                    '  -F "file=@/path/to/image.jpg" {base}/media'
                ),
            ),
            Endpoint(
                "GET",
                "/media",
                "List assets with filters and paging.",
                "按筛选与分页列出素材。",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  "{base}/media?limit=20"',
            ),
            Endpoint(
                "GET",
                "/media/{media_id}",
                "One asset's metadata and URLs.",
                "单个素材的元数据与地址。",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/media/<media-uuid>',
            ),
        ),
    ),
    Group(
        key="analytics",
        title_en="Analytics",
        title_zh="数据分析",
        intro_en="Studio syncs analytics hourly, so polling faster than that only burns quota.",
        intro_zh="Studio 每小时同步一次分析数据，比这更频繁地轮询只会白白消耗额度。",
        endpoints=(
            Endpoint(
                "GET",
                "/analytics/accounts/{account_id}",
                "Account summary over a 7/30/90-day window.",
                "账号在 7/30/90 天窗口内的汇总。",
                "view_analytics",
                example=(
                    'curl -sS -H "Authorization: Bearer $API_KEY" \\\n'
                    '  "{base}/analytics/accounts/<account-uuid>?days=30"'
                ),
            ),
            Endpoint(
                "GET",
                "/analytics/posts/{post_id}",
                "Per-platform metrics for one post.",
                "单帖的逐平台指标。",
                "view_analytics",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/analytics/posts/<post-uuid>',
            ),
        ),
    ),
    Group(
        key="inbox",
        title_en="Inbox",
        title_zh="收件箱",
        intro_en="Read comments, mentions, DMs and reviews, then draft a reply. Sending needs its own permission. For YouTube, show youtube_video_title, youtube_uploader, the full body and youtube_reply_as before a public reply. Check reply_eligibility.can_send. Sentiment is not provided.",
        intro_zh="读取评论、提及、私信与评价并起草回复；发送需要单独权限。公开回复 YouTube 顶层评论前，展示视频标题、上传者、正文和发送频道，核对 reply_eligibility.can_send。YouTube 不提供情感评分。",
        endpoints=(
            Endpoint(
                "GET",
                "/inbox",
                "List inbox messages, filtered and paged.",
                "按状态、类型、账号筛选并分页列出收件箱消息。",
                "use_inbox",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  "{base}/inbox?status=open&limit=20"',
            ),
            Endpoint(
                "GET",
                "/inbox/{message_id}",
                "One message with its reply thread.",
                "单条消息及其回复串。",
                "use_inbox",
                example='curl -sS -H "Authorization: Bearer $API_KEY" \\\n  {base}/inbox/<message-uuid>',
            ),
            Endpoint(
                "POST",
                "/inbox/{message_id}/replies",
                "Draft a reply; send:true delivers it immediately.",
                "起草回复；send:true 立即投递。",
                "use_inbox（发送另需 reply_from_inbox）",
                example=(
                    'curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n'
                    '  -H "Content-Type: application/json" \\\n'
                    '  -d \'{"body":"Thanks for reaching out.","send":false}\' \\\n'
                    "  {base}/inbox/<message-uuid>/replies"
                ),
            ),
            Endpoint(
                "POST",
                "/inbox/replies/{reply_id}/send",
                "Deliver a draft reply to the platform.",
                "把草稿回复投递到平台。",
                "reply_from_inbox",
                example='curl -sS -X POST -H "Authorization: Bearer $API_KEY" \\\n  {base}/inbox/replies/<reply-uuid>/send',
            ),
        ),
    ),
)

RATE_LIMITS: tuple[tuple[str, str, str], ...] = (
    ("Per key, writes", "每 key 写入", "120 / minute"),
    ("Per key, reads", "每 key 读取", "300 / minute"),
    ("Per workspace, all keys", "每工作区合计", "1000 / minute"),
    ("Per key, everything", "每 key 全部调用", "1,000 / hour"),
    ("Per key, everything", "每 key 全部调用", "20,000 / day"),
)

PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("create_posts", "建草稿与改稿"),
    ("publish_directly", "直接发布与排期"),
    ("upload_media", "上传素材"),
    ("view_analytics", "读分析数据"),
    ("use_inbox", "读收件箱、起草回复"),
    ("reply_from_inbox", "把回复发到平台"),
    ("edit_media", "编辑素材元数据"),
    ("approve_posts", "审批帖子"),
)

MCP_TOOLS: tuple[tuple[str, str], ...] = (
    ("list_accounts", "列出可操作的账号"),
    ("create_draft", "建草稿"),
    ("schedule_post", "一步创建并排期"),
    ("schedule_draft", "给已有草稿排期"),
    ("get_post", "读帖子状态"),
    ("list_posts", "列出帖子"),
    ("cancel_post", "退回草稿"),
    ("search_media", "搜索素材"),
    ("get_media", "读单个素材"),
    ("upload_media", "上传小文件（base64，≤1 MB）"),
    ("get_account_analytics", "账号分析"),
    ("get_post_analytics", "单帖分析"),
    ("list_inbox_messages", "列出收件箱"),
    ("get_inbox_message", "读单条消息"),
    ("create_reply_draft", "起草回复"),
    ("update_reply_draft", "改写草稿"),
    ("discard_reply_draft", "丢弃草稿"),
    ("send_reply", "发送回复"),
)
