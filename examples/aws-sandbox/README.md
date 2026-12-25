# AWS sandbox

A first live run that cannot touch anything you care about: two small web servers behind a load balancer, open only to
your IP address, in one CloudFormation stack.

You need the AWS CLI logged in to a **non-production** account with rights to create EC2, load balancer, Auto Scaling and
IAM policy resources, plus k6 and faultpilot.

```bash
export AWS_REGION=ap-south-1
./run.sh up      # shows what it will create, then asks
./run.sh test    # prints the exact commands first, then runs both experiments
./run.sh down    # deletes everything
```

You are billed for two t3.micro instances, a load balancer and public IPv4 addresses until you run `down`.

| Experiment | What should happen |
|---|---|
| `lose-one-server` | `HELD`: the load balancer sends everyone to the other server |
| `lose-every-server` | `ABORTED` by the guardrail, then recovery once new servers boot |

So `test` finishes with exit code 1, which is expected here.

The stack also creates a policy (output `PolicyArn`) holding the only two permissions faultpilot itself needs. Attach it
to a separate role for repeat runs, so faultpilot does not run with your admin login. `./run.sh test` also reads the
stack outputs, which needs `cloudformation:DescribeStacks`.
