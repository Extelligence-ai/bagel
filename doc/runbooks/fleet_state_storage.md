# Persistent fleet state on Linux

Default quickstart services require no fleet state provisioning. Persistent fleet
state is enabled explicitly with:

```sh
docker compose -f compose.yaml -f compose.fleet.yaml run --service-ports ros2-kilted
```

Use the overlay for every subsequent fleet run and recreation. The overlay refuses to auto-create the four fleet state bind sources. Before starting
an enabled fleet service, provision these directories for its image's runtime UID
and GID. This avoids Docker creating root-owned directories. Keep the same HOME
and directories across recreation. Do not share these directories between robots;
each robot requires its own HOME, identity and Compose project.

Set IMAGE to the exact built image ID (`sha256:...`), not a mutable tag. Inspect
its architecture and revision before use. These commands start only `id`, without
network access or enrollment; they do not start Bagel:

```sh
runtime_uid=$(docker run --rm --network none --entrypoint id "$IMAGE" -u)
runtime_gid=$(docker run --rm --network none --entrypoint id "$IMAGE" -g)
printf 'Runtime UID=%s GID=%s\n' "$runtime_uid" "$runtime_gid"
```

On the Linux Docker host, create **new** directories as that numeric owner:

```sh
(
# Create the parent as the invoking user, never via sudo.
mkdir -p "$HOME/.bagel"
for name in fleet-spool fleet-artifacts delivery capture-ownership; do
  path="$HOME/.bagel/$name"
  if test -e "$path" || test -L "$path"; then
    printf 'Existing path: inspect ownership and preserve contents: %s\n' "$path"
    exit 1
  fi
done
for name in fleet-spool fleet-artifacts delivery capture-ownership; do
  sudo install -d -m 0700 -o "$runtime_uid" -g "$runtime_gid" "$HOME/.bagel/$name"
done
)
```

Existing directories require explicit operator inspection; never recursively chown,
remove or replace existing state to make startup pass. Identity, artifacts and
capabilities retain their existing separate provisioning instructions in compose.yaml.
On Docker Desktop, host ownership translation differs: verify actual write access
from the runtime user rather than treating a successful host mkdir as proof.
Neither `docker compose down` nor container recreation deletes these host binds.
Keep state and identity together for rollback; do not use `down --volumes` or prune.
