# Payments Service Incident Runbook

## Severity Levels

SEV1 means customer payments are failing for more than 5% of traffic; page the on-call
engineer immediately and open an incident bridge. SEV2 means degraded latency (p99
above 2 seconds) with no failed payments. SEV3 covers internal tooling issues.

## Error Code PAY-5021

Error PAY-5021 means the card network gateway timed out. First check the gateway status
page. If the gateway is healthy, restart the payments-connector deployment with
`kubectl rollout restart deploy/payments-connector -n payments`. If errors continue for
more than 10 minutes, fail over to the secondary acquirer by setting the feature flag
`acquirer.secondary.enabled` to true.

## Database Failover

The primary PostgreSQL cluster uses synchronous replication to one standby in another
availability zone. Automatic failover is handled by Patroni and typically completes in
under 30 seconds. After failover, verify replication lag is below 1 MB before closing
the incident.

## Postmortems

Every SEV1 and SEV2 incident requires a blameless postmortem published within 5
business days, including a timeline, root cause, and at least one preventive action
item with an owner.
