-- Lets a league admin attach a PDF for the League Rules (in addition to
-- the plain-text custom_rules_text already supported), per Trent's
-- request to upload a PDF for the rules. One PDF per league, stored at a
-- FIXED path (<league_id>/rules.pdf) so re-uploading overwrites in place
-- rather than piling up orphaned files -- no separate cleanup step
-- needed the way avatars' per-upload-unique-filename approach requires.
--
-- Supabase's own getPublicUrl() for a given path is otherwise stable even
-- after the underlying file is overwritten, which would make browsers/CDNs
-- keep serving a stale cached copy after a re-upload -- so the URL this
-- stores in leagues.rules_pdf_url always carries a "?v=<upload timestamp>"
-- cache-busting query param set at upload time (see shared.py's
-- upload_league_rules_pdf() / docs/js/rules.js's onUploadPdf()), not the
-- bare getPublicUrl() result.

insert into storage.buckets (id, name, public)
values ('league-rules-pdfs', 'league-rules-pdfs', true)
on conflict (id) do nothing;

-- Same "readable by all" shape as the avatars/chat-images buckets already
-- use (see pg_policies) -- these pools are private among friends anyway,
-- and the rules PDF is meant to be visible to every player regardless.
create policy "public can view league rules pdfs" on storage.objects
  for select using (bucket_id = 'league-rules-pdfs');

-- Upload/replace/delete are all gated by is_league_admin() against the
-- league_id encoded as this object's own top-level folder name (same
-- storage.foldername() technique the avatars bucket's own-folder check
-- already uses, just checking league admin instead of "is this my own
-- folder") -- not the simpler "any authenticated user" chat-images uses,
-- since unlike a chat image this represents the league's official rules.
create policy "league admins can upload rules pdf" on storage.objects
  for insert with check (
    bucket_id = 'league-rules-pdfs'
    and auth.role() = 'authenticated'
    and is_league_admin((storage.foldername(name))[1]::bigint)
  );

create policy "league admins can replace rules pdf" on storage.objects
  for update using (
    bucket_id = 'league-rules-pdfs'
    and is_league_admin((storage.foldername(name))[1]::bigint)
  ) with check (
    bucket_id = 'league-rules-pdfs'
    and is_league_admin((storage.foldername(name))[1]::bigint)
  );

create policy "league admins can delete rules pdf" on storage.objects
  for delete using (
    bucket_id = 'league-rules-pdfs'
    and is_league_admin((storage.foldername(name))[1]::bigint)
  );

alter table leagues add column if not exists rules_pdf_url text;

-- Same small-dedicated-RPC shape as update_league_rules (20261211_league_rules.sql)
-- right next to it -- kept separate from that one too, so either the text
-- or the PDF can be updated/cleared independently.
create or replace function update_league_rules_pdf(p_league_id bigint, p_rules_pdf_url text)
returns void language plpgsql security definer as $$
begin
  if not is_league_admin(p_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  update leagues set rules_pdf_url = p_rules_pdf_url where id = p_league_id;
end;
$$;
grant execute on function update_league_rules_pdf(bigint, text) to authenticated;
