#!/usr/bin/env node
import 'source-map-support/register';
import * as cdk from 'aws-cdk-lib';
import { GmaInvestmentAgentStack } from '../lib/agentcore-stack';

const app = new cdk.App();

new GmaInvestmentAgentStack(app, 'GmaInvestmentAgentStack', {});
