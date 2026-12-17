# MSU NPRDC inventory operations

## Requisitions

1. The technician selects a lab and opens **Requisitions**. Each request tracks one catalog product in its catalog unit.
2. Stores issues an available quantity or forwards the remainder with a shortage note. Stock comes only from active central locations. Issue uses the earliest eligible expiry first.
3. Procurement opens **Stores requests** and records the order after placing it with a supplier. An order linked to a request must cover its outstanding amount. The application sends no external orders. Older pending and approved orders remain available as earlier drafts.
4. Stores selects the matching PO on **Receive stock**. The supplier and product must match. Each partial delivery is recorded. The request returns to Stores after full delivery or cancellation. Stores then issues the remaining quantity from eligible central stock.
5. The original requester confirms what Stores issued. Confirmation records acknowledgement. The stock transfer occurs at issue time. Do not record the delivery twice.

Admin sees the full request trail and can manage catalog data, users, budgets and existing inventory corrections. Admin does not approve requests or place orders. The bell shows open requests for admins, items waiting on Stores or Procurement for those teams, and unconfirmed issues for technicians. Open the bell for additional alerts.

## Balances and stocktaking

**Lab stock** shows physical lots. A technician can record use with a reference. Linked master records use physical lots for that lab only. Unlinked records use opening quantity and historical transactions. Preserve the original logs. Reconcile identifiers, archived items, units, expiry and stock already recorded in Stores before running the existing legacy migration. It creates separate catalog records and opening lots. No automatic matching by product name is performed.

Stores schedules a count by location and records positive-balance lots. A variance requires an explanation. Review the differences and post together. If a discrepant lot changed, use **Recount**. Recount resets the draft lines. A closed count remains available for review. Unexpected products and zero-balance lots require separate investigation.

**Analytics** uses the selected date range for movements and order creation. Inventory values use current master costs. Days left divides eligible lot quantities by average daily use over the selected period. This estimate excludes transfers, waste and products without use history. Received value is not evidence of payment. Budget totals cover whole order months by currency. An overrun does not block an order. Print through the browser or download CSV.

Camera scanning requires HTTPS or localhost, browser barcode detection and permission. A USB scanner or typed code works in the search fields. The connectivity warning does not queue writes. After a connection failure, verify history before resubmitting.

## Backup and service deployment

The production templates under `deploy/` target a Linux host running systemd, Python 3.11 or later, a local virtual environment, Gunicorn and a reverse proxy with HTTPS. They are inactive until installed. The Windows development workstation does not run these units.

- Set the service account, application directory and environment file paths for the host. The sample uses account `inventory`, app directory `/opt/lab-inventory` and environment file `/etc/lab-inventory.env`. Supply the existing production settings including `APP_ENV`, `DATABASE_URL`, `SECRET_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD` and `BACKUP_DIR`. Check for a conflicting project .env because config.py loads it with override enabled.
- Use a restricted backup directory on separate protected storage. Configure retention and available-space alerts there. This utility never prunes old files. Back up the source spreadsheets and local attachments separately. The database snapshot covers database contents only.
- Run `python maintenance.py` before starting the updated app. Database startup creates additional tables. SQLite snapshots are copied to a temporary restore database and integrity checked. PostgreSQL needs compatible pg_dump and pg_restore executables and a direct connection. The utility checks that the archive is readable and writes a separate SHA-256 checksum.
- Restore SQLite with `python maintenance.py --restore-copy SOURCE.sqlite3 NEW.sqlite3`. An existing target is refused. For PostgreSQL, compare the checksum and restore into an empty isolated database with `pg_restore --exit-on-error --no-owner --dbname=inventory_restore SOURCE.dump`. Check row counts, balances, order history and a sample of linked records before considering a cutover. Never perform a restore drill on production.
- Install the five unit files into the host's systemd unit directory. Run `systemctl daemon-reload`, then `systemctl enable --now lab-inventory.service lab-health.timer lab-backup.timer`. Gunicorn starts on loopback port 8000 with automatic restart on failure. The health check runs every minute and the backup runs at 02:00 server time. Missed backups run when the timer resumes. Failures are recorded in the journal. External alert delivery requires the host monitoring provider.
- Verify with `systemctl list-timers`, `journalctl -u lab-inventory -u lab-backup -u lab-health` and a restore drill. A successful health response checks database connectivity, not every workflow.

## Local verification

Run `python check_load.py` for the four-worker disposable SQLite smoke test. Run `python check_tests.py` for the isolated unit and workflow tests. Both ignore the project's database URL. The source workbook check skips if either local diagnostic workbook is missing. These checks do not measure production capacity.
