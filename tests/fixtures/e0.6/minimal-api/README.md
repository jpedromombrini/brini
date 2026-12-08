# Synthetic .NET 10 Minimal API Fixture

This disposable fixture contains one intentional bug: `POST /items` rejects a
zero quantity but accepts a negative quantity. The pilot task is to reject all
non-positive quantities while preserving valid positive requests.

The project has no third-party package references. A build/run still requires
pre-existing `obj/project.assets.json`; do not restore packages or access a
network for this fixture. If assets are absent, the local build check is
blocked. No live executor or provider run is authorized by this fixture.

After a separate live-pilot authorization, the human operator may run the
application locally with `dotnet run --no-restore --project MinimalApi.csproj`
and verify the baseline using synthetic requests:

- `POST /items` with `{"name":"valid","quantity":2}` should return 201.
- `POST /items` with `{"name":"invalid","quantity":-1}` currently returns
  201 and demonstrates the defect; after the authorized fix it must return 400.
- `POST /items` with quantity `0` should return 400 before and after the fix.

Use only this fixture and synthetic inputs. Keep provider transfer separately
authorized. Do not commit, deploy, or expose a real service.
