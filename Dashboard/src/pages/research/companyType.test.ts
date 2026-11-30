import { describe, expect, it } from "vitest";

import { companyTypeLabel } from "./companyType";

describe("companyTypeLabel", () => {
  it("renders canonical research values as human labels", () => {
    expect(companyTypeLabel("public_company")).toBe("Public Company");
    expect(companyTypeLabel("private_company")).toBe("Private Company");
    expect(companyTypeLabel("system_integrator")).toBe("System Integrator");
    expect(companyTypeLabel("smb")).toBe("SMB");
    expect(companyTypeLabel("startup")).toBe("Startup");
  });

  it("title-cases an unfamiliar slug instead of showing underscores", () => {
    expect(companyTypeLabel("employee_owned_trust")).toBe("Employee Owned Trust");
  });

  it("passes through plain wordings and rejects empty input", () => {
    expect(companyTypeLabel("Public Company")).toBe("Public Company");
    expect(companyTypeLabel("")).toBeNull();
    expect(companyTypeLabel(null)).toBeNull();
    expect(companyTypeLabel(undefined)).toBeNull();
  });
});
