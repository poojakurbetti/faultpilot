# AWS, Azure and Google Cloud

faultpilot calls the vendor's CLI (`aws`, `az`, `gcloud`), so it uses whatever login, role or workload identity that
CLI has. It never asks for or stores cloud credentials.

```yaml
targets:
  web:    {kind: aws, resource: ec2, account_id: "111122223333", region: ap-south-1, instance_id: i-0abc}
  orders: {kind: aws, resource: ecs, account_id: "111122223333", region: ap-south-1, cluster: shop, service: orders}
  fleet:  {kind: aws, resource: asg, account_id: "111122223333", region: ap-south-1, group: web}
  az-out: {kind: aws, resource: fis, account_id: "111122223333", region: ap-south-1, template_id: EXT123}
  vm:     {kind: azure, resource: vm, subscription: "<id>", resource_group: shop, name: web-1}
  vmss:   {kind: azure, resource: vmss, subscription: "<id>", resource_group: shop, name: web}
  studio: {kind: azure, resource: chaos-studio, subscription: "<id>", resource_group: shop, name: zone-down}
  gvm:    {kind: gcp, resource: vm, project: my-project, zone: asia-south1-a, name: web-1}
  mig:    {kind: gcp, resource: mig, project: my-project, region: asia-south1, name: web}
```

AWS also accepts `profile`. Quote `account_id`, or YAML may drop leading zeros.

New to this? [examples/aws-sandbox](../examples/aws-sandbox) creates a throwaway AWS target for a first live run.

**Always start with** `faultpilot preflight --env <name>`. It reads the current state and prints the inject and undo
commands without running them.

## Permissions

Grant only what your targets need, limited to those resources.

| Target | Needs |
|---|---|
| ec2 | `ec2:DescribeInstances`, `StopInstances`, `StartInstances`, `RebootInstances` |
| ecs | `ecs:DescribeServices`, `UpdateService`, `ListTasks`, `StopTask` |
| asg | `autoscaling:DescribeAutoScalingGroups`, `SetDesiredCapacity` |
| fis | `fis:StartExperiment`, `StopExperiment`, plus the role inside the template |
| azure vm, vmss | Virtual Machine Contributor on the resource |
| chaos-studio | read, `start` and `cancel` on `Microsoft.Chaos/experiments` |
| gcp vm, mig | `compute.instances.get/stop/start/reset`, `compute.instanceGroupManagers.get/update` |

## Things to know

- Stopping and starting machines takes minutes. Recovery is timed from when the undo finishes; allow for boot time with
  a longer `phases.recovery` and `slo.recover_within`.
- Autoscalers may change the size you set. That is often the behaviour you want to test.
- Stopping an instance inside an Auto Scaling group makes AWS replace it, so use `asg` or `ecs` there.
- A stopped VM with a temporary public IP may come back with a different one.
- Managed experiments (FIS, Chaos Studio) roll back in their own way. Undo only asks them to stop.
- To add latency between cloud services, run faultpilot next to the app and use a `proxy` target.
