"""Зведення для власника: скільком бот помагає, як швидко і що оцінили.

Запити тут навмисно сирим SQL: це аналітика з віконними й ordered-set
функціями (`lag`, `percentile_cont`), і на ORM вона читалася б утричі довше,
ніж сама ідея.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Скільки останніх оцінених відповідей показувати.
RATED_LIMIT = 6
# Скільки найчастіших інлайн-запитів з вибором показувати.
TOP_CHOSEN_LIMIT = 5

SUMMARY = text("""
with bounds as (
    -- Вікно рухоме, від «зараз». А «сьогодні» — київське, не UTC: база пише
    -- час у UTC, тож із півночі до третьої ночі «сьогодні» по UTC означало б
    -- учорашній день.
    select now() - make_interval(days => :days) as since,
           date_trunc('day', now() at time zone 'Europe/Kyiv')
               at time zone 'Europe/Kyiv' as today
),
paired as (
    select m.role, m.created_at, m.rating,
           -- Тривалість генерації: питання штампується на початку запиту,
           -- відповідь — у кінці, тож різниця пари і є часом відповіді.
           extract(epoch from m.created_at
                   - lag(m.created_at) over (partition by m.session_id
                                             order by m.id)) as secs
    from messages m
)
select
    (select count(*) from users) as users,
    (select count(distinct s.user_id)
       from chat_sessions s
       join messages m on m.session_id = s.id
      where m.role = 'user'
        and m.created_at >= (select since from bounds)) as users_active,
    count(*) filter (where role = 'user') as questions,
    count(*) filter (where role = 'user'
                       and created_at >= (select since from bounds))
        as questions_window,
    count(*) filter (where role = 'user'
                       and created_at >= (select today from bounds))
        as questions_today,
    count(*) filter (where rating = 1) as likes,
    count(*) filter (where rating = -1) as dislikes,
    percentile_cont(0.5) within group (order by secs)
        filter (where role = 'assistant'
                  and created_at >= (select since from bounds))
        as median_secs
from paired
""")

# Питання до оціненої відповіді — найближче попереднє повідомлення юзера в тій
# самій сесії. Саме воно й цікаве: без нього «👎» нічого не каже.
RATED = text("""
select a.rating, a.created_at, a.content as answer,
       u.telegram_username,
       -- журнал прогону (`chain.run_record`); у відповідей до M1 — null
       a.run,
       (select q.content from messages q
         where q.session_id = a.session_id
           and q.role = 'user'
           and q.id < a.id
         order by q.id desc
         limit 1) as question
from messages a
join chat_sessions s on s.id = a.session_id
join users u on u.id = s.user_id
where a.rating is not null
order by a.id desc
limit :limit
""")


# Інлайн за вікно: питання боту з чужих чатів і надіслані стікери.
INLINE = text("""
with since as (select now() - make_interval(days => :days) as at)
select
    count(a.id) as inline_questions,
    count(distinct s.user_id) as inline_askers,
    count(a.id) filter (where a.run->>'inline' = 'full') as inline_full,
    (select count(*) from inline_choices
      where kind = 'sticker' and created_at >= (select at from since))
        as sticker_choices
from messages a
join chat_sessions s on s.id = a.session_id
where s.inline and a.role = 'assistant'
  and a.created_at >= (select at from since)
""")

# Хто натискав Start за вікно, скільки з них так і не дали номера і скільки
# разів сюди переходили з картки інфобук-бота.
STARTS = text("""
select count(distinct s.telegram_id) as starters,
       count(distinct s.telegram_id) filter (where u.id is null) as unlinked,
       count(*) filter (where s.source = 'infobook') as card_taps
from bot_starts s
left join users u on u.telegram_id = s.telegram_id
where s.created_at >= now() - make_interval(days => :days)
""")

# Запити, після яких людина надіслала стікер, — найчастіші.
TOP_CHOSEN = text("""
select query, count(*) as times,
       percentile_cont(0.5) within group (order by rank) as median_rank
from inline_choices
where kind = 'sticker'
  and created_at >= now() - make_interval(days => :days)
group by query
order by times desc, max(id) desc
limit :limit
""")


async def overview(db: AsyncSession, days: int = 7) -> dict:
    summary = (await db.execute(SUMMARY, {"days": days})).mappings().one()
    rated = (await db.execute(RATED, {"limit": RATED_LIMIT})).mappings().all()
    inline = (await db.execute(INLINE, {"days": days})).mappings().one()
    starts = (await db.execute(STARTS, {"days": days})).mappings().one()
    chosen = (
        (await db.execute(TOP_CHOSEN, {"days": days, "limit": TOP_CHOSEN_LIMIT}))
        .mappings()
        .all()
    )
    return {
        "days": days,
        **dict(summary),
        **dict(inline),
        **dict(starts),
        "rated": [dict(row) for row in rated],
        "top_chosen": [dict(row) for row in chosen],
    }
