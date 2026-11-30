-- добавляет общую таблицу переводов, не изменяя оригиналы и старую таблицу
begin;
create table if not exists cookbook_translations (
    recipe_id integer not null references cookbook(recipe_id) on delete cascade,
    locale varchar(2) not null,
    recipe_name varchar(300) not null,
    description text not null,
    source_hash varchar(64) not null,
    model varchar(100) not null,
    created timestamp without time zone not null default current_timestamp,
    updated timestamp without time zone not null default current_timestamp,
    primary key (recipe_id, locale),
    constraint ck_cookbook_translation_locale check (locale in ('en', 'es', 'uk'))
);

-- переносит английские записи вместе с версиями и датами только при отсутствии пары
insert into cookbook_translations (
    recipe_id, locale, recipe_name, description, source_hash, model, created, updated
)
select
    recipe_id,
    'en',
    recipe_name,
    description,
    source_hash,
    model,
    created,
    updated
from cookbook_en
where recipe_id in (select recipe_id from cookbook)
on conflict (recipe_id, locale) do nothing;
commit;
-- права на новую таблицу выдаются рабочей роли отдельно владельцем схемы
