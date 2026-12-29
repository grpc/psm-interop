# This folder contains scripts to delete leaked resources from test runs


## Regional AppNet cleanup

Regional tests create a global health check and a regional backend service
that references it. Global cleanup alone cannot release that dependency.
For TD cleanup, opt in with `--td_regions=us-west1` (or a comma-separated
list of regions). The default is global only. Check the project, regions,
`--keep_hours` and keep list, then use `--dry_run` to evaluate rules and
inspect candidate regional AppNet dependencies without deleting anything.

For generated test suffixes, the cleaner checks the age, attached NEG names,
and references of the regional AppNet resources before removing the gRPC
route, mesh and backend service, in that order. It verifies each deletion
before proceeding to global cleanup. A mismatch or an unexpected API failure
fails closed for that suffix, records an error, and continues processing
remaining resources. This does not remove Kubernetes finalizers.
