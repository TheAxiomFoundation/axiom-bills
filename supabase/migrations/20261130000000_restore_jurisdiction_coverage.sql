-- Mark the seven jurisdictions whose coverage migrations exist only in SQLite.
update bills.jurisdictions
   set coverage = 'full'
 where coverage <> 'full'
   and code in ('us-ar', 'us-az', 'us-ca', 'us-ct', 'us-dc', 'us-ga', 'us-hi');

-- Also repair deployments where unqualified historical updates did not land.
update bills.jurisdictions
   set coverage = 'full'
 where coverage <> 'full'
   and code in (
     'us-ia', 'us-il', 'us-in', 'us-ky', 'us-la', 'us-me', 'us-mi', 'us-mo',
     'us-ms', 'us-mt', 'us-nh', 'us-nj', 'us-nm', 'us-nv', 'us-ok', 'us-pa',
     'us-sc', 'us-tn', 'us-tx', 'us-va', 'us-vt', 'us-wa', 'us-wv'
   );
