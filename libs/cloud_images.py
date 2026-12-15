#!/usr/bin/env python3
"""
The images a public cloud provider publishes for the operating systems SUSE does not publish, looked up by product
name so a lab definition never carries an AMI ID that goes stale. Which image a product is on AWS is read from the
image catalogue (libs/image_catalogue.py), where an operator can change it.

SUSE's own products (SLES, SL Micro, openSUSE Leap) come from libs/suse_catalogue.py instead, which reads SUSE's
public image tracker. This module covers the rest, through two mechanisms:

  - An AWS Systems Manager public parameter, where the vendor publishes one. The parameter always names that
    vendor's current AMI in the caller's region, so there is nothing to search and nothing to match by name.
  - ec2 describe-images restricted to the vendor's own AWS account ID, where no such parameter exists. The owner
    restriction is what makes the name pattern safe: without it, any account could publish an image whose name
    matches and be picked up.

    aws_product_image(product, arch, run_aws)  -> AMI ID, or "" when the product is not one this module knows
    product_names()                            -> every product name a lab definition may use, with what it means
"""
# Part of lab-in-a-box
# Author/s: Raul Mahiques
# License: GPLv3

__version__ = "__LABVERSION__"

import image_catalogue

# product name -> {"label", then "ssm" per architecture, or "owner" with a "name" pattern per architecture and an
# optional "include_deprecated"}: the "aws" block of every product in the image catalogue (libs/image_catalogue.py).
AWS_PRODUCTS = image_catalogue.target_products("aws")


def aws_product_image(product: str, arch: str, run_aws) -> str:
    """
    The current AMI ID for `product` ("ubuntu24.04", "rhel9", ...) on `arch` ("x86_64" or "arm64").

    `run_aws` is a callable taking the `aws` CLI arguments after the region and output format and returning the
    parsed JSON, i.e. AWSBackend._aws. The region is therefore the caller's, never this module's business.

    Returns "" when `product` is not a known product name, so a caller can fall through to its other resolvers and
    finally to treating the value as a literal image ID. Raises RuntimeError, from `run_aws`, when the lookup itself
    fails, and ValueError when a known product has no image for `arch`.
    """
    entry = AWS_PRODUCTS.get(str(product or "").strip().lower())
    if not entry:
        return ""
    if "ssm" in entry:
        path = entry["ssm"].get(arch)
        if not path:
            raise ValueError("no {} image is published for architecture '{}'".format(product, arch))
        result = run_aws("ssm", "get-parameters", "--names", path)
        parameters = (result or {}).get("Parameters") or []
        if not parameters:
            raise ValueError("AWS published no value for the {} image parameter '{}' in this "
                             "region".format(product, path))
        return parameters[0].get("Value", "")

    pattern = entry["name"].get(arch)
    if not pattern:
        raise ValueError("no {} image is published for architecture '{}'".format(product, arch))
    deprecated = ["--include-deprecated"] if entry.get("include_deprecated") else []
    result = run_aws("ec2", "describe-images", "--owners", entry["owner"], *deprecated,
                     "--filters", "Name=name,Values={}".format(pattern),
                     "Name=architecture,Values={}".format(arch),
                     "Name=state,Values=available")
    images = (result or {}).get("Images") or []
    if not images:
        raise ValueError("account {} publishes no available {} image matching '{}' in this "
                         "region".format(entry["owner"], product, pattern))
    return max(images, key=lambda image: image.get("CreationDate", "")).get("ImageId", "")


# The product names SUSE's own image tracker answers, which libs/suse_catalogue.py resolves rather than this module.
# A version is optional and may be a service pack: "sles15.7" is SLES 15 SP7, "sles" is the newest SLES there is.
SUSE_PRODUCTS = {
    # Bring-your-own-subscription (BYOS) is the default for SLES/SL Micro: no provider marketplace
    # per-hour subscription charge on top of the instance price, but no repositories until the
    # node is registered (scc_regcode, or an SMLM server through client_registration). "-payg"
    # after any of these opts back into the pay-as-you-go image instead, auto-registered against
    # the provider's own update infrastructure, no regcode needed.
    "sles": "the newest SUSE Linux Enterprise Server, any version (BYOS)",
    "sles16": "the newest SUSE Linux Enterprise Server 16.x (BYOS)",
    "sles15.7": "SUSE Linux Enterprise Server 15 SP7 (BYOS)",
    "sles16-payg": "the newest SUSE Linux Enterprise Server 16.x, pay-as-you-go",
    "sles15.7-payg": "SUSE Linux Enterprise Server 15 SP7, pay-as-you-go",
    "slmicro": "the newest SUSE Linux Micro, any version (BYOS)",
    "slmicro6.1": "SUSE Linux Micro 6.1 (BYOS)",
    "slmicro6.1-payg": "SUSE Linux Micro 6.1, pay-as-you-go",
    "leap": "the newest openSUSE Leap",
    # "-byos" is still accepted (now a no-op, since it's the default).
    "sles16-byos": "SUSE Linux Enterprise Server 16.x, bring your own subscription",
    "sles15.7-byos": "SUSE Linux Enterprise Server 15 SP7, bring your own subscription",
    "slmicro6.1-byos": "SUSE Linux Micro 6.1, bring your own subscription",
}


def product_names() -> dict:
    """
    Every product name a lab definition's SOURCE_IMAGE may use instead of an image file or a provider image ID,
    mapped to what it resolves to: the image catalogue's products and the SUSE names resolved through SUSE's own
    image tracker. The one source of truth for the web builder's own list of them and for the documentation.
    """
    names = dict(SUSE_PRODUCTS)
    names.update(image_catalogue.product_names())
    return names
