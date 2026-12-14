-- Keep one day of dashboard.snapshot telemetry. The dashboard reads only the newest
-- snapshot; without this, snapshots (about 0.9 MB each, about 1,900 a day) filled the disk.
-- Apply as the table owner after trader.observability.SCHEMA. Safe to re-apply.
-- Each new snapshot removes at most five expired ones, so one insert never does unbounded work.
CREATE OR REPLACE FUNCTION public.prune_dashboard_snapshots() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  DELETE FROM public.telemetry_events WHERE event_id IN (
    SELECT event_id FROM public.telemetry_events
    WHERE name = 'dashboard.snapshot' AND at < NEW.at - interval '1 day'
    ORDER BY at LIMIT 5 FOR UPDATE SKIP LOCKED);
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.prune_dashboard_snapshots() FROM PUBLIC;
DROP TRIGGER IF EXISTS dashboard_snapshot_retention ON public.telemetry_events;
CREATE TRIGGER dashboard_snapshot_retention AFTER INSERT ON public.telemetry_events
FOR EACH ROW WHEN (NEW.name = 'dashboard.snapshot')
EXECUTE FUNCTION public.prune_dashboard_snapshots();
